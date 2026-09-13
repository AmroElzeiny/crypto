from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from typing import Any

from .config import RuntimeConfig
from .models import Candle, MarketSnapshot, PositionState, SymbolSpec
from .utils import now_ts, timeframe_to_seconds

try:
    import pybit._websocket_stream as pybit_websocket_stream
    import pybit.unified_trading as pybit_unified_trading
    from pybit.unified_trading import HTTP, WebSocket
except Exception:  # pragma: no cover - optional during static validation
    pybit_websocket_stream = None
    pybit_unified_trading = None
    HTTP = None
    WebSocket = None


LOGGER = logging.getLogger(__name__)
MAX_BYBIT_KLINE_LIMIT = 1000


def _optional_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def normalize_wallet_coin(coin: dict[str, Any]) -> dict[str, float]:
    wallet_balance = float(_optional_float(coin.get("walletBalance")) or 0.0)
    equity = float(_optional_float(coin.get("equity")) or wallet_balance)
    available_balance = _optional_float(coin.get("availableBalance"))
    available_to_withdraw = _optional_float(coin.get("availableToWithdraw"))
    transfer_balance = _optional_float(coin.get("transferBalance"))
    locked = max(0.0, float(_optional_float(coin.get("locked")) or 0.0))

    available_quote: float | None = None
    for candidate in (available_balance, available_to_withdraw, transfer_balance):
        if candidate is not None and candidate > 0:
            available_quote = float(candidate)
            break
    if available_quote is None:
        free_balance = max(wallet_balance - locked, 0.0)
        if free_balance > 0:
            available_quote = free_balance
        else:
            for candidate in (available_balance, available_to_withdraw, transfer_balance):
                if candidate is not None:
                    available_quote = max(float(candidate), 0.0)
                    break
    if available_quote is None:
        available_quote = max(wallet_balance, 0.0)

    return {
        "wallet_balance": wallet_balance,
        "equity": equity,
        "available_balance": float(available_balance or 0.0),
        "available_to_withdraw": float(available_to_withdraw or 0.0),
        "transfer_balance": float(transfer_balance or 0.0),
        "locked": locked,
        "available_quote": available_quote,
    }


def normalize_wallet_account(account: dict[str, Any]) -> dict[str, float]:
    return {
        "wallet_balance": float(_optional_float(account.get("totalWalletBalance")) or 0.0),
        "equity": float(_optional_float(account.get("totalEquity")) or 0.0),
        "available_quote": float(_optional_float(account.get("totalAvailableBalance")) or 0.0),
        "margin_balance": float(_optional_float(account.get("totalMarginBalance")) or 0.0),
        "perp_upl": float(_optional_float(account.get("totalPerpUPL")) or 0.0),
        "initial_margin": float(_optional_float(account.get("totalInitialMargin")) or 0.0),
        "maintenance_margin": float(_optional_float(account.get("totalMaintenanceMargin")) or 0.0),
    }


if pybit_unified_trading is not None and "{TLD}" not in getattr(pybit_unified_trading, "PUBLIC_WSS", ""):
    # Older pybit builds hardcode `.com` for public websocket URLs. Patch the
    # template so env-driven regional domains continue to work.
    pybit_unified_trading.PUBLIC_WSS = "wss://{SUBDOMAIN}.{DOMAIN}.{TLD}/v5/public/{CHANNEL_TYPE}"

if pybit_websocket_stream is not None and not getattr(pybit_websocket_stream._WebSocketManager, "_po3_safe_ping_patch", False):
    def _safe_send_custom_ping(self) -> None:
        if getattr(self, "exited", False):
            return
        ws = getattr(self, "ws", None)
        if ws is None or not self.is_connected():
            return
        try:
            ws.send(self.custom_ping_message)
        except Exception as exc:  # pragma: no cover - depends on websocket timing
            if exc.__class__.__name__ == "WebSocketConnectionClosedException":
                logger = getattr(pybit_websocket_stream, "logger", LOGGER)
                logger.debug("Ignoring late ping on closed websocket %s", getattr(self, "ws_name", "unknown"))
                return
            raise

    def _safe_send_initial_ping(self) -> None:
        if getattr(self, "exited", False):
            return
        timer = pybit_websocket_stream.threading.Timer(self.ping_interval, self._send_custom_ping)
        timer.daemon = True
        self._custom_ping_timer = timer
        timer.start()

    def _safe_exit(self) -> None:
        self.exited = True
        timer = getattr(self, "_custom_ping_timer", None)
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass
            self._custom_ping_timer = None
        ws = getattr(self, "ws", None)
        if ws is None:
            return
        try:
            ws.close()
        except Exception:
            return
        deadline = time.time() + 2.0
        while getattr(ws, "sock", None) and time.time() < deadline:
            time.sleep(0.01)

    pybit_websocket_stream._WebSocketManager._send_custom_ping = _safe_send_custom_ping
    pybit_websocket_stream._WebSocketManager._send_initial_ping = _safe_send_initial_ping
    pybit_websocket_stream._WebSocketManager.exit = _safe_exit
    pybit_websocket_stream._WebSocketManager._po3_safe_ping_patch = True


class BybitExchangeAdapter:
    def __init__(self, config: RuntimeConfig):
        self.config = config
        if HTTP is None:
            self.http_private = None
            self.http_public = None
        else:
            self.http_private = self._build_http_client(private=True)
            self.http_public = self._build_http_client(private=False)
        self.http = self.http_private
        self.ws_private = None
        self.ws_public = None
        self._public_stream_signature: tuple[tuple[str, ...], str] | None = None
        self._public_request_timestamps: list[float] = []
        self._public_rate_limit_until = 0.0

    def _product_category(self) -> str:
        return self.config.product_category()

    def _is_derivatives(self) -> bool:
        return bool(self.config.is_derivatives)

    @staticmethod
    def _as_bool(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        return str(value or "").strip().lower() in {"1", "true", "yes", "on"}

    def _public_websocket_demo_flag(self) -> bool:
        return False

    def _http_base_url(self, *, private: bool) -> str:
        if private:
            return self.config.bybit.api_base_url
        if self.config.bybit.public_api_base_url:
            return self.config.bybit.public_api_base_url
        if self.config.bybit.demo:
            api_base_url = self.config.bybit.api_base_url.lower()
            if "api-demo" in api_base_url:
                return ""
        return self.config.bybit.api_base_url

    def _build_http_client(self, *, private: bool) -> Any:
        client = HTTP(
            testnet=self.config.bybit.testnet,
            demo=self.config.bybit.demo if private else False,
            domain=self.config.bybit.api_domain,
            tld=self.config.bybit.api_tld,
            api_key=self.config.bybit.api_key if private else None,
            api_secret=self.config.bybit.api_secret if private else None,
            recv_window=self.config.bybit.recv_window,
            timeout=self.config.bybit.request_timeout_sec,
        )
        base_url = self._http_base_url(private=private)
        if base_url:
            client.endpoint = base_url.rstrip("/")
        return client

    @staticmethod
    def _ws_can_reuse(ws: Any) -> bool:
        if ws is None:
            return False
        is_connected = getattr(ws, "is_connected", None)
        if callable(is_connected):
            try:
                return bool(is_connected())
            except Exception:
                return False
        return not bool(getattr(ws, "exited", False))

    @property
    def private_ready(self) -> bool:
        return bool(self.http_private and self.config.bybit.api_key and self.config.bybit.api_secret)

    def _require_private_http(self) -> Any:
        if self.http_private is None:
            raise RuntimeError("pybit is not installed")
        return self.http_private

    def _require_public_http(self) -> Any:
        if self.http_public is None:
            raise RuntimeError("pybit is not installed")
        return self.http_public

    def _public_http_candidates(self) -> list[Any]:
        candidates: list[Any] = []
        for client in (self.http_public, self.http_private):
            if client is None:
                continue
            endpoint = getattr(client, "endpoint", "")
            if any(getattr(existing, "endpoint", None) == endpoint for existing in candidates):
                continue
            candidates.append(client)
        return candidates

    @staticmethod
    def _is_rate_limit_error(exc: Exception) -> bool:
        raw = str(exc or "").lower()
        return (
            "retcode: 10006" in raw
            or "too many visits" in raw
            or "access too frequent" in raw
            or "rate limit" in raw
            or "429" in raw
        )

    @staticmethod
    def _is_missing_public_rate_reset_header_error(exc: Exception) -> bool:
        raw = str(exc or "").lower()
        return "x-bapi-limit-reset-timestamp" in raw

    def _wait_public_rate_slot(self) -> None:
        limit = int(max(0.0, float(self.config.bybit.public_rest_max_requests_per_sec or 0.0)))
        now = time.monotonic()
        if self._public_rate_limit_until > now:
            time.sleep(max(0.0, self._public_rate_limit_until - now))
            now = time.monotonic()
        if limit <= 0:
            return
        window_start = now - 1.0
        self._public_request_timestamps = [stamp for stamp in self._public_request_timestamps if stamp >= window_start]
        if len(self._public_request_timestamps) >= limit:
            sleep_for = max(0.0, 1.0 - (now - self._public_request_timestamps[0])) + 0.02
            time.sleep(sleep_for)
            now = time.monotonic()
            window_start = now - 1.0
            self._public_request_timestamps = [stamp for stamp in self._public_request_timestamps if stamp >= window_start]
        self._public_request_timestamps.append(now)

    def _call_public(self, method_name: str, **kwargs: Any) -> Any:
        last_error: Exception | None = None
        self._wait_public_rate_slot()
        for client in self._public_http_candidates():
            method = getattr(client, method_name)
            for attempt in range(2):
                try:
                    return method(**kwargs)
                except Exception as exc:
                    last_error = exc
                    if self._is_missing_public_rate_reset_header_error(exc) and attempt == 0:
                        backoff = max(0.25, min(2.0, float(self.config.bybit.public_rest_rate_limit_backoff_sec or 0.0)))
                        self._public_rate_limit_until = max(self._public_rate_limit_until, time.monotonic() + backoff)
                        time.sleep(backoff)
                        continue
                    if self._is_rate_limit_error(exc) or self._is_missing_public_rate_reset_header_error(exc):
                        backoff = max(0.0, float(self.config.bybit.public_rest_rate_limit_backoff_sec or 0.0))
                        self._public_rate_limit_until = max(self._public_rate_limit_until, time.monotonic() + backoff)
                    LOGGER.warning(
                        "Public Bybit REST call %s failed via %s: %s",
                        method_name,
                        getattr(client, "endpoint", "unknown"),
                        exc,
                    )
                    break
        if last_error is not None:
            raise last_error
        raise RuntimeError("pybit is not installed")

    def server_time(self) -> int:
        payload = self._call_public("get_server_time")
        time_second = payload.get("timeSecond") or payload.get("result", {}).get("timeSecond")
        if time_second:
            return int(time_second)
        return int(payload.get("time", 0) // 1000)

    def get_symbol_specs(self) -> dict[str, SymbolSpec]:
        cursor = ""
        specs: dict[str, SymbolSpec] = {}
        category = self._product_category()
        while True:
            kwargs: dict[str, Any] = {"category": category, "limit": 1000}
            if self._is_derivatives() and self.config.derivatives_settle_coin:
                kwargs["settleCoin"] = self.config.derivatives_settle_coin
            if cursor:
                kwargs["cursor"] = cursor
            response = self._call_public("get_instruments_info", **kwargs)
            result = response.get("result", {})
            for item in result.get("list", []):
                if item.get("status") != "Trading":
                    continue
                quote_coin = item.get("quoteCoin") or self.config.bybit.quote_coin
                settle_coin = item.get("settleCoin", "")
                if not self._is_derivatives() and quote_coin != self.config.bybit.quote_coin:
                    continue
                if self._is_derivatives() and self.config.derivatives_settle_coin:
                    if settle_coin and settle_coin != self.config.derivatives_settle_coin:
                        continue
                    if not settle_coin and not str(item.get("symbol", "")).endswith(self.config.derivatives_settle_coin):
                        continue
                price_filter = item.get("priceFilter", {})
                lot_filter = item.get("lotSizeFilter", {})
                margin_trading = item.get("marginTrading", "none")
                min_notional = float(
                    lot_filter.get(
                        "minNotionalValue",
                        lot_filter.get("minOrderAmt", lot_filter.get("minOrderValue", 0.0)),
                    )
                    or 0.0
                )
                max_order_qty = float(lot_filter.get("maxOrderQty", 0.0) or 0.0)
                leverage_filter = item.get("leverageFilter", {})
                specs[item["symbol"]] = SymbolSpec(
                    symbol=item["symbol"],
                    base_coin=item.get("baseCoin", ""),
                    quote_coin=quote_coin,
                    status=item.get("status", ""),
                    tick_size=float(price_filter.get("tickSize", 0.0) or 0.0),
                    qty_step=float(lot_filter.get("qtyStep", lot_filter.get("basePrecision", 0.0)) or 0.0),
                    base_precision=float(lot_filter.get("basePrecision", 0.0) or 0.0),
                    quote_precision=float(lot_filter.get("quotePrecision", 0.0) or 0.0),
                    min_order_qty=float(lot_filter.get("minOrderQty", 0.0) or 0.0),
                    min_order_amt=float(lot_filter.get("minOrderAmt", min_notional) or min_notional),
                    max_order_amt=float(lot_filter.get("maxOrderAmt", 0.0) or 0.0),
                    max_limit_order_qty=float(lot_filter.get("maxLimitOrderQty", max_order_qty) or 0.0),
                    max_market_order_qty=float(lot_filter.get("maxMarketOrderQty", max_order_qty) or 0.0),
                    margin_trading=margin_trading,
                    usd_index_price=float(item.get("usdIndexPrice", 0.0) or 0.0),
                    tick_value=float(price_filter.get("tickSize", 0.0) or 0.0),
                    product_category=category,
                    contract_type=str(item.get("contractType", self.config.derivatives_contract_type if self._is_derivatives() else "") or ""),
                    settle_coin=settle_coin,
                    max_order_qty=max_order_qty,
                    min_notional=min_notional,
                    max_leverage=float(leverage_filter.get("maxLeverage", 0.0) or 0.0),
                    contract_value=float(item.get("contractValue", 1.0) or 1.0),
                    price_scale=int(float(item.get("priceScale", 0) or 0)),
                    unified_margin_trade=self._as_bool(item.get("unifiedMarginTrade", False)),
                )
            cursor = result.get("nextPageCursor") or ""
            if not cursor:
                break
        return specs

    def get_ticker_snapshots(self) -> dict[str, MarketSnapshot]:
        category = self._product_category()
        response = self._call_public("get_tickers", category=category)
        result = response.get("result", {})
        snapshots: dict[str, MarketSnapshot] = {}
        for item in result.get("list", []):
            symbol = item.get("symbol", "")
            quote_suffix = self.config.derivatives_settle_coin if self._is_derivatives() else self.config.bybit.quote_coin
            if quote_suffix and not symbol.endswith(quote_suffix):
                continue
            last_price = float(item.get("lastPrice", 0.0) or 0.0)
            mark_price = float(item.get("markPrice", 0.0) or 0.0)
            index_price = float(item.get("indexPrice", 0.0) or 0.0)
            next_funding_time = int(float(item.get("nextFundingTime", 0.0) or 0.0))
            if next_funding_time > 1_000_000_000_000:
                next_funding_time = int(next_funding_time / 1000)
            basis_pct = 0.0
            if index_price > 0 and mark_price > 0:
                basis_pct = (mark_price - index_price) / index_price
            mark_last_deviation_pct = 0.0
            if last_price > 0 and mark_price > 0:
                mark_last_deviation_pct = abs(mark_price - last_price) / last_price
            snapshots[symbol] = MarketSnapshot(
                symbol=symbol,
                last_price=last_price,
                bid1_price=float(item.get("bid1Price", 0.0) or 0.0),
                ask1_price=float(item.get("ask1Price", 0.0) or 0.0),
                bid1_size=float(item.get("bid1Size", 0.0) or 0.0),
                ask1_size=float(item.get("ask1Size", 0.0) or 0.0),
                turnover24h=float(item.get("turnover24h", 0.0) or 0.0),
                volume24h=float(item.get("volume24h", 0.0) or 0.0),
                price24h_pcnt=float(item.get("price24hPcnt", 0.0) or 0.0),
                high_price24h=float(item.get("highPrice24h", 0.0) or 0.0),
                low_price24h=float(item.get("lowPrice24h", 0.0) or 0.0),
                usd_index_price=float(item.get("usdIndexPrice", 0.0) or 0.0),
                mark_price=mark_price,
                index_price=index_price,
                open_interest=float(item.get("openInterest", 0.0) or 0.0),
                funding_rate=float(item.get("fundingRate", 0.0) or 0.0),
                next_funding_time=next_funding_time,
                basis_pct=basis_pct,
                mark_last_deviation_pct=mark_last_deviation_pct,
            )
        return snapshots

    def get_top_volume_symbols(self, limit: int | None = None) -> list[str]:
        snapshots = self.get_ticker_snapshots()
        ranked = sorted(
            (
                snapshot.symbol
                for snapshot in snapshots.values()
                if snapshot.turnover24h > 0 and snapshot.symbol.endswith(self.config.bybit.quote_coin)
            ),
            key=lambda symbol: snapshots[symbol].turnover24h,
            reverse=True,
        )
        return ranked[: limit or self.config.bybit.top_n_universe]

    def get_klines(self, symbol: str, interval: str, limit: int) -> list[Candle]:
        request_limit = max(1, min(int(limit or 1), MAX_BYBIT_KLINE_LIMIT))
        response = self._call_public("get_kline", category=self._product_category(), symbol=symbol, interval=interval, limit=request_limit)
        return self._rows_to_candles(response.get("result", {}).get("list", []), interval, reference_ts=now_ts())

    def _rows_to_candles(self, rows: list[list[Any]], interval: str, *, reference_ts: int | None = None) -> list[Candle]:
        candles: list[Candle] = []
        seconds = timeframe_to_seconds(interval)
        effective_now = int(reference_ts if reference_ts is not None else now_ts())
        for row in rows:
            start_ts = int(int(row[0]) / 1000)
            end_ts = start_ts + seconds
            is_confirmed = effective_now >= end_ts
            candles.append(
                Candle(
                    start_ts=start_ts,
                    end_ts=end_ts,
                    interval=interval,
                    open=float(row[1]),
                    high=float(row[2]),
                    low=float(row[3]),
                    close=float(row[4]),
                    volume=float(row[5]),
                    turnover=float(row[6]) if len(row) > 6 else 0.0,
                    confirm=is_confirmed,
                    last_trade_ts=end_ts if is_confirmed else max(start_ts, min(effective_now, end_ts)),
                )
            )
        candles.sort(key=lambda candle: candle.start_ts, reverse=True)
        return candles

    def get_klines_range(self, symbol: str, interval: str, start_ts: int, end_ts: int, limit: int = 1000) -> list[Candle]:
        if end_ts <= start_ts:
            return []
        request_limit = max(1, min(int(limit or 1), MAX_BYBIT_KLINE_LIMIT))
        collected: dict[int, Candle] = {}
        cursor_end = end_ts
        while cursor_end > start_ts:
            response = self._call_public(
                "get_kline",
                category=self._product_category(),
                symbol=symbol,
                interval=interval,
                start=int(start_ts * 1000),
                end=int(cursor_end * 1000),
                limit=request_limit,
            )
            page = self._rows_to_candles(
                response.get("result", {}).get("list", []),
                interval,
                reference_ts=min(int(end_ts), now_ts()),
            )
            if not page:
                break
            for candle in page:
                if candle.start_ts < start_ts or candle.start_ts > end_ts:
                    continue
                collected[candle.start_ts] = candle
            oldest = min(candle.start_ts for candle in page)
            if oldest <= start_ts or len(page) < limit:
                break
            cursor_end = oldest - 1
        candles = list(collected.values())
        candles.sort(key=lambda candle: candle.start_ts, reverse=True)
        return candles

    def _get_wallet_account(self) -> dict[str, Any]:
        if not self.private_ready:
            return {}
        client = self._require_private_http()
        response = client.get_wallet_balance(accountType=self.config.bybit.account_type)
        accounts = response.get("result", {}).get("list", [])
        if not accounts:
            return {}
        return accounts[0] or {}

    @staticmethod
    def _normalize_wallet_balances(account: dict[str, Any]) -> dict[str, dict[str, float]]:
        balances: dict[str, dict[str, float]] = {}
        for coin in account.get("coin", []):
            name = coin.get("coin", "")
            if not name:
                continue
            balances[name] = normalize_wallet_coin(coin)
        return balances

    def get_wallet_balances(self) -> dict[str, dict[str, float]]:
        account = self._get_wallet_account()
        if not account:
            return {}
        return self._normalize_wallet_balances(account)

    def get_wallet_snapshot(self) -> dict[str, Any]:
        if not self.private_ready:
            return {"wallet_balance": 0.0, "equity": 0.0, "available_quote": 0.0, "coins": {}}
        account = self._get_wallet_account()
        balances = self._normalize_wallet_balances(account)
        account_totals = normalize_wallet_account(account)
        quote = balances.get(self.config.bybit.quote_coin, {})
        use_account_totals = self._is_derivatives() and self.config.bybit.account_type.upper() == "UNIFIED"
        total_wallet_balance = _optional_float(account.get("totalWalletBalance")) if use_account_totals else None
        total_equity = _optional_float(account.get("totalEquity")) if use_account_totals else None
        total_available_balance = _optional_float(account.get("totalAvailableBalance")) if use_account_totals else None
        used_account_totals = any(value is not None for value in (total_wallet_balance, total_equity, total_available_balance))
        return {
            "wallet_balance": float(
                total_wallet_balance
                if total_wallet_balance is not None
                else quote.get("wallet_balance", 0.0)
                or 0.0
            ),
            "equity": float(
                total_equity
                if total_equity is not None
                else quote.get("equity", quote.get("wallet_balance", 0.0))
                or 0.0
            ),
            "available_quote": float(
                total_available_balance
                if total_available_balance is not None
                else quote.get("available_quote", quote.get("wallet_balance", 0.0))
                or 0.0
            ),
            "coins": balances,
            "account_totals": account_totals,
            "balance_source": "account_totals" if used_account_totals else "quote_coin",
        }

    def place_order(self, **kwargs: Any) -> dict[str, Any]:
        if self.config.dry_run:
            LOGGER.info("Dry-run order: %s", kwargs)
            return {"retCode": 0, "result": {"orderId": f"dry_{kwargs.get('orderLinkId', 'order')}"}, "dry_run": True}
        if not self.private_ready:
            raise RuntimeError("Bybit private API credentials are not configured")
        client = self._require_private_http()
        return client.place_order(**kwargs)

    def cancel_order(self, symbol: str, *, order_id: str = "", order_link_id: str = "") -> dict[str, Any]:
        if self.config.dry_run:
            return {"retCode": 0, "result": {"orderId": order_id, "orderLinkId": order_link_id}, "dry_run": True}
        if not self.private_ready:
            raise RuntimeError("Bybit private API credentials are not configured")
        client = self._require_private_http()
        kwargs = {"category": self._product_category(), "symbol": symbol}
        if order_id:
            kwargs["orderId"] = order_id
        if order_link_id:
            kwargs["orderLinkId"] = order_link_id
        return client.cancel_order(**kwargs)

    def _apply_private_listing_scope(self, kwargs: dict[str, Any], symbol: str | None = None) -> dict[str, Any]:
        if symbol:
            kwargs["symbol"] = symbol
        elif self._is_derivatives() and self.config.derivatives_settle_coin:
            kwargs["settleCoin"] = self.config.derivatives_settle_coin
        return kwargs

    def cancel_all_orders(self, symbol: str | None = None) -> dict[str, Any]:
        if self.config.dry_run:
            return {"retCode": 0, "result": {"symbol": symbol or ""}, "dry_run": True}
        if not self.private_ready:
            raise RuntimeError("Bybit private API credentials are not configured")
        client = self._require_private_http()
        kwargs: dict[str, Any] = {"category": self._product_category()}
        self._apply_private_listing_scope(kwargs, symbol)
        return client.cancel_all_orders(**kwargs)

    def get_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        if not self.private_ready:
            return []
        client = self._require_private_http()
        kwargs: dict[str, Any] = {"category": self._product_category(), "limit": 50}
        self._apply_private_listing_scope(kwargs, symbol)
        response = client.get_open_orders(**kwargs)
        return response.get("result", {}).get("list", [])

    def get_order_history(self, symbol: str | None = None) -> list[dict[str, Any]]:
        if not self.private_ready:
            return []
        client = self._require_private_http()
        kwargs: dict[str, Any] = {"category": self._product_category(), "limit": 50}
        self._apply_private_listing_scope(kwargs, symbol)
        response = client.get_order_history(**kwargs)
        return response.get("result", {}).get("list", [])

    def get_executions(self, symbol: str | None = None) -> list[dict[str, Any]]:
        if not self.private_ready:
            return []
        client = self._require_private_http()
        kwargs: dict[str, Any] = {"category": self._product_category(), "limit": 100}
        self._apply_private_listing_scope(kwargs, symbol)
        response = client.get_executions(**kwargs)
        return response.get("result", {}).get("list", [])

    def get_positions(self, symbol: str | None = None) -> list[dict[str, Any]]:
        if not self._is_derivatives() or not self.private_ready:
            return []
        client = self._require_private_http()
        kwargs: dict[str, Any] = {"category": self._product_category(), "settleCoin": self.config.derivatives_settle_coin}
        if symbol:
            kwargs["symbol"] = symbol
            kwargs.pop("settleCoin", None)
        response = client.get_positions(**kwargs)
        return response.get("result", {}).get("list", [])

    @staticmethod
    def _position_state_from_row(row: dict[str, Any]) -> PositionState:
        def as_bool(value: Any) -> bool:
            if isinstance(value, bool):
                return value
            return str(value).strip().lower() in {"1", "true", "yes", "y"}
        updated_at = int(float(row.get("updatedTime", 0.0) or 0.0))
        created_at = int(float(row.get("createdTime", 0.0) or 0.0))
        if updated_at > 1_000_000_000_000:
            updated_at = int(updated_at / 1000)
        if created_at > 1_000_000_000_000:
            created_at = int(created_at / 1000)
        return PositionState(
            symbol=str(row.get("symbol", "") or ""),
            side=str(row.get("side", "") or ""),
            position_idx=int(float(row.get("positionIdx", 0) or 0)),
            size=float(row.get("size", 0.0) or 0.0),
            avg_price=float(row.get("avgPrice", 0.0) or 0.0),
            mark_price=float(row.get("markPrice", 0.0) or 0.0),
            liquidation_price=float(row.get("liqPrice", row.get("liquidationPrice", 0.0)) or 0.0),
            take_profit=float(row.get("takeProfit", 0.0) or 0.0),
            stop_loss=float(row.get("stopLoss", 0.0) or 0.0),
            unrealized_pnl=float(row.get("unrealisedPnl", row.get("unrealizedPnl", 0.0)) or 0.0),
            realized_pnl=float(row.get("curRealisedPnl", row.get("realisedPnl", 0.0)) or 0.0),
            leverage=float(row.get("leverage", 0.0) or 0.0),
            margin_mode=str(row.get("tradeMode", row.get("marginMode", "")) or ""),
            position_value=float(row.get("positionValue", 0.0) or 0.0),
            initial_margin=float(row.get("positionIM", row.get("initialMargin", 0.0)) or 0.0),
            maintenance_margin=float(row.get("positionMM", row.get("maintenanceMargin", 0.0)) or 0.0),
            auto_add_margin=as_bool(row.get("autoAddMargin", False)),
            created_at=created_at,
            updated_at=updated_at,
        )

    def get_position_states(self, symbol: str | None = None) -> list[PositionState]:
        return [self._position_state_from_row(row) for row in self.get_positions(symbol)]

    def _configured_position_mode_code(self) -> int:
        return 3 if self.config.derivatives_position_mode == "hedge" else 0

    def _configured_position_idx_set(self) -> set[int]:
        return {1, 2} if self.config.derivatives_position_mode == "hedge" else {0}

    @staticmethod
    def _is_idempotent_derivatives_config_error(exc: Exception) -> bool:
        code = str(getattr(exc, "status_code", "") or "")
        message = str(getattr(exc, "message", str(exc)) or "").lower()
        return code in {"110025", "110026", "110043"} or "not modified" in message or "not been modified" in message

    @staticmethod
    def _bybit_error_code(exc: Exception) -> str:
        code = str(getattr(exc, "status_code", "") or "")
        if code:
            return code
        match = re.search(r"ErrCode:\s*(\d+)", str(exc))
        return match.group(1) if match else ""

    def _is_leverage_config_error(self, exc: Exception) -> bool:
        if self._is_idempotent_derivatives_config_error(exc):
            return False
        code = self._bybit_error_code(exc)
        message = str(exc).lower()
        return (
            code in {"110013", "110086", "110087", "110089", "110090", "110092"}
            or "maxleverage" in message
            or "risk limit" in message
            or "cannot set leverage" in message
            or "adjust leverage" in message
        )

    @staticmethod
    def _max_leverage_hint_from_error(exc: Exception) -> float:
        match = re.search(r"maxLeverage\s*\[\s*([0-9]+(?:\.[0-9]+)?)\s*\]", str(exc), flags=re.IGNORECASE)
        if not match:
            return 0.0
        raw = float(match.group(1))
        return raw / 100.0 if raw > 100.0 else raw

    def _lower_leverage_candidates(self, current_leverage: float, *, max_hint: float = 0.0) -> list[float]:
        if not self.config.derivatives_leverage_retry_enable:
            return []
        attempts = max(0, int(self.config.derivatives_leverage_retry_max_attempts or 0))
        if attempts <= 0:
            return []
        step = max(0.0, float(self.config.derivatives_leverage_retry_step or 0.0))
        min_leverage = max(1.0, float(self.config.derivatives_leverage_retry_min or 1.0))
        current = max(1.0, float(current_leverage or self.config.derivatives_leverage or 1.0))
        if step <= 0 or current <= min_leverage:
            return []
        values: list[float] = []
        for _ in range(attempts):
            next_leverage = max(min_leverage, current - step)
            if max_hint > 0 and max_hint < next_leverage:
                next_leverage = max(min_leverage, max_hint)
            if next_leverage >= current:
                break
            values.append(round(next_leverage, 8))
            current = next_leverage
            if current <= min_leverage:
                break
        return values

    def _set_derivatives_leverage_once(self, symbol: str, *, buy_leverage: float, sell_leverage: float) -> dict[str, Any]:
        client = self._require_private_http()
        return client.set_leverage(
            category=self._product_category(),
            symbol=symbol,
            buyLeverage=str(buy_leverage),
            sellLeverage=str(sell_leverage),
        )

    def _set_derivatives_leverage_with_fallback(
        self,
        symbol: str,
        *,
        buy_leverage: float,
        sell_leverage: float,
        first_error: Exception,
    ) -> tuple[dict[str, Any], float, float, list[dict[str, Any]]]:
        history: list[dict[str, Any]] = []
        max_hint = self._max_leverage_hint_from_error(first_error)
        start = max(float(buy_leverage or 0.0), float(sell_leverage or 0.0))
        candidates = self._lower_leverage_candidates(start, max_hint=max_hint)
        last_error = first_error
        for attempt, leverage in enumerate(candidates, start=1):
            candidate_buy = min(float(buy_leverage or leverage), leverage)
            candidate_sell = min(float(sell_leverage or leverage), leverage)
            try:
                response = self._set_derivatives_leverage_once(symbol, buy_leverage=candidate_buy, sell_leverage=candidate_sell)
                history.append(
                    {
                        "attempt": attempt,
                        "buy_leverage": candidate_buy,
                        "sell_leverage": candidate_sell,
                        "previous_error": str(last_error),
                        "response": response,
                    }
                )
                return response, candidate_buy, candidate_sell, history
            except Exception as exc:
                if self._is_idempotent_derivatives_config_error(exc):
                    response = {"retCode": 0, "idempotent": True, "message": str(exc)}
                    history.append(
                        {
                            "attempt": attempt,
                            "buy_leverage": candidate_buy,
                            "sell_leverage": candidate_sell,
                            "previous_error": str(last_error),
                            "response": response,
                        }
                    )
                    return response, candidate_buy, candidate_sell, history
                history.append(
                    {
                        "attempt": attempt,
                        "buy_leverage": candidate_buy,
                        "sell_leverage": candidate_sell,
                        "previous_error": str(last_error),
                        "error": str(exc),
                    }
                )
                if not self._is_leverage_config_error(exc):
                    raise
                last_error = exc
        raise last_error

    @staticmethod
    def _is_unified_margin_switch_forbidden_error(exc: Exception) -> bool:
        code = str(getattr(exc, "status_code", "") or "")
        message = str(getattr(exc, "message", str(exc)) or "").lower()
        return code == "100028" or "unified account is forbidden" in message or "cannot be accessed by unified account users" in message

    def _should_skip_margin_mode_switch(self) -> tuple[bool, str]:
        if not self.config.derivatives_configure_margin_mode:
            return True, "disabled_by_config"
        if self.config.bybit.account_type.upper() == "UNIFIED" and self._product_category() == "linear":
            return True, "unified_linear_margin_mode_account_level"
        return False, ""

    def configure_position_mode(self) -> dict[str, Any]:
        if not self._is_derivatives() or not self.config.derivatives_configure_on_startup:
            return {"configured": False, "reason": "derivatives_disabled"}
        mode_code = self._configured_position_mode_code()
        kwargs: dict[str, Any] = {
            "category": self._product_category(),
            "mode": mode_code,
        }
        if self.config.derivatives_settle_coin:
            kwargs["coin"] = self.config.derivatives_settle_coin
        if self.config.dry_run:
            LOGGER.info("Dry-run derivatives position mode configuration: %s", kwargs)
            return {
                "configured": True,
                "dry_run": True,
                "expected_mode": self.config.derivatives_position_mode,
                "payload": kwargs,
            }
        if self.http_private is None:
            raise RuntimeError("pybit is not installed; cannot configure Bybit derivatives position mode")
        if not self.private_ready:
            raise RuntimeError("Bybit private API credentials are not configured")
        client = self._require_private_http()
        method = getattr(client, "switch_position_mode", None)
        if not callable(method):
            raise RuntimeError("pybit HTTP client does not expose switch_position_mode for Bybit V5 position-mode configuration")
        try:
            response = method(**kwargs)
        except Exception as exc:
            if self._is_idempotent_derivatives_config_error(exc):
                return {
                    "configured": True,
                    "idempotent": True,
                    "expected_mode": self.config.derivatives_position_mode,
                    "payload": kwargs,
                    "message": str(exc),
                }
            raise
        return {
            "configured": True,
            "expected_mode": self.config.derivatives_position_mode,
            "payload": kwargs,
            "response": response,
        }

    def verify_position_mode(self, symbol: str | None = None) -> dict[str, Any]:
        if not self._is_derivatives():
            return {"verified": True, "reason": "spot_mode"}
        expected_mode = self.config.derivatives_position_mode
        expected_indices = self._configured_position_idx_set()
        if self.config.dry_run:
            return {
                "verified": True,
                "dry_run": True,
                "expected_mode": expected_mode,
                "expected_position_indices": sorted(expected_indices),
                "symbol": symbol or "",
            }
        if self.http_private is None:
            return {
                "verified": False,
                "expected_mode": expected_mode,
                "error": "pybit_not_installed",
                "reject_code": "derivatives_position_mode_mismatch",
            }
        if not self.private_ready:
            return {
                "verified": False,
                "expected_mode": expected_mode,
                "error": "private_api_not_ready",
                "reject_code": "derivatives_position_mode_mismatch",
            }
        rows = self.get_positions(symbol)
        observed_indices: set[int] = set()
        mismatches: list[dict[str, Any]] = []
        for row in rows:
            try:
                idx = int(float(row.get("positionIdx", 0) or 0))
            except (TypeError, ValueError):
                idx = 0
            observed_indices.add(idx)
            if idx not in expected_indices:
                mismatches.append(
                    {
                        "symbol": row.get("symbol", symbol or ""),
                        "side": row.get("side", ""),
                        "positionIdx": idx,
                    }
                )
        if mismatches:
            return {
                "verified": False,
                "expected_mode": expected_mode,
                "expected_position_indices": sorted(expected_indices),
                "observed_position_indices": sorted(observed_indices),
                "mismatches": mismatches,
                "reject_code": "derivatives_position_mode_mismatch",
            }
        if not rows:
            return {
                "verified": True,
                "expected_mode": expected_mode,
                "expected_position_indices": sorted(expected_indices),
                "observed_position_indices": [],
                "empty_position_rows": True,
                "verification_warning": "position_mode_unverifiable_no_position_rows",
                "symbol": symbol or "",
            }
        return {
            "verified": True,
            "expected_mode": expected_mode,
            "expected_position_indices": sorted(expected_indices),
            "observed_position_indices": sorted(observed_indices),
            "symbol": symbol or "",
        }

    def set_trading_stop(
        self,
        *,
        symbol: str,
        position_idx: int,
        take_profit: float = 0.0,
        stop_loss: float = 0.0,
        trailing_stop: float = 0.0,
        active_price: float = 0.0,
    ) -> dict[str, Any]:
        if not self._is_derivatives():
            return {"retCode": 0, "retMsg": "spot_noop", "result": {}}
        kwargs: dict[str, Any] = {
            "category": self._product_category(),
            "symbol": symbol,
            "positionIdx": int(position_idx),
            "tpslMode": self.config.derivatives_tpsl_mode,
            "tpTriggerBy": self.config.derivatives_tp_trigger_by,
            "slTriggerBy": self.config.derivatives_sl_trigger_by,
        }
        if take_profit > 0:
            kwargs["takeProfit"] = str(take_profit)
        if stop_loss > 0:
            kwargs["stopLoss"] = str(stop_loss)
        if trailing_stop > 0:
            kwargs["trailingStop"] = str(trailing_stop)
        if active_price > 0:
            kwargs["activePrice"] = str(active_price)
        if self.config.dry_run:
            LOGGER.info("Dry-run trading-stop: %s", kwargs)
            return {"retCode": 0, "result": kwargs, "dry_run": True}
        if not self.private_ready:
            raise RuntimeError("Bybit private API credentials are not configured")
        client = self._require_private_http()
        return client.set_trading_stop(**kwargs)

    def configure_derivatives_symbol(self, symbol: str) -> dict[str, Any]:
        if not self._is_derivatives() or not self.config.derivatives_configure_on_startup:
            return {"configured": False, "reason": "derivatives_disabled"}
        if self.config.dry_run:
            LOGGER.info(
                "Dry-run derivatives symbol configuration: symbol=%s margin_mode=%s buy_leverage=%s sell_leverage=%s position_mode=%s",
                symbol,
                self.config.derivatives_margin_mode,
                self.config.derivatives_buy_leverage,
                self.config.derivatives_sell_leverage,
                self.config.derivatives_position_mode,
            )
            return {"configured": True, "dry_run": True}
        if not self.private_ready:
            raise RuntimeError("Bybit private API credentials are not configured")
        client = self._require_private_http()
        result: dict[str, Any] = {"configured": True, "symbol": symbol, "steps": []}
        applied_buy_leverage = float(self.config.derivatives_buy_leverage)
        applied_sell_leverage = float(self.config.derivatives_sell_leverage)
        try:
            leverage_response = self._set_derivatives_leverage_once(
                symbol=symbol,
                buy_leverage=applied_buy_leverage,
                sell_leverage=applied_sell_leverage,
            )
            result["steps"].append({"set_leverage": leverage_response})
        except Exception as exc:
            if self._is_idempotent_derivatives_config_error(exc):
                result["steps"].append({"set_leverage": {"idempotent": True, "message": str(exc)}})
            elif self._is_leverage_config_error(exc):
                try:
                    leverage_response, applied_buy_leverage, applied_sell_leverage, retry_history = self._set_derivatives_leverage_with_fallback(
                        symbol,
                        buy_leverage=applied_buy_leverage,
                        sell_leverage=applied_sell_leverage,
                        first_error=exc,
                    )
                    result["steps"].append(
                        {
                            "set_leverage": leverage_response,
                            "fallback": True,
                            "requested_buy_leverage": self.config.derivatives_buy_leverage,
                            "requested_sell_leverage": self.config.derivatives_sell_leverage,
                            "applied_buy_leverage": applied_buy_leverage,
                            "applied_sell_leverage": applied_sell_leverage,
                            "initial_error": str(exc),
                            "retry_history": retry_history,
                        }
                    )
                except Exception as retry_exc:
                    result["configured"] = False
                    result["set_leverage_error"] = str(retry_exc)
                    if self.config.derivatives_fail_if_configure_failed:
                        raise
            else:
                result["configured"] = False
                result["set_leverage_error"] = str(exc)
                if self.config.derivatives_fail_if_configure_failed:
                    raise
        skip_margin, skip_reason = self._should_skip_margin_mode_switch()
        if skip_margin:
            result["steps"].append({"switch_margin_mode": {"skipped": True, "reason": skip_reason}})
            return result
        try:
            margin_mode = "ISOLATED_MARGIN" if self.config.derivatives_margin_mode == "isolated" else "REGULAR_MARGIN"
            margin_response = client.switch_margin_mode(
                category=self._product_category(),
                symbol=symbol,
                tradeMode=1 if self.config.derivatives_margin_mode == "isolated" else 0,
                buyLeverage=str(applied_buy_leverage),
                sellLeverage=str(applied_sell_leverage),
                marginMode=margin_mode,
            )
            result["steps"].append({"switch_margin_mode": margin_response})
        except Exception as exc:
            if self._is_idempotent_derivatives_config_error(exc):
                result["steps"].append({"switch_margin_mode": {"idempotent": True, "message": str(exc)}})
            elif self._is_unified_margin_switch_forbidden_error(exc):
                result["steps"].append({"switch_margin_mode": {"skipped": True, "reason": "unified_account_forbidden", "message": str(exc)}})
            else:
                result["configured"] = False
                result["switch_margin_mode_error"] = str(exc)
                if self.config.derivatives_fail_if_configure_failed:
                    raise
        return result

    def set_derivatives_leverage(self, symbol: str, *, buy_leverage: float, sell_leverage: float) -> dict[str, Any]:
        if not self._is_derivatives():
            return {"configured": False, "reason": "spot_mode"}
        category = self._product_category()
        kwargs = {
            "category": category,
            "symbol": symbol,
            "buyLeverage": str(buy_leverage),
            "sellLeverage": str(sell_leverage),
        }
        if self.config.dry_run:
            LOGGER.info("Dry-run set derivatives leverage: %s", kwargs)
            return {"retCode": 0, "result": kwargs, "dry_run": True}
        if not self.private_ready:
            raise RuntimeError("Bybit private API credentials are not configured")
        client = self._require_private_http()
        try:
            response = self._set_derivatives_leverage_once(symbol, buy_leverage=buy_leverage, sell_leverage=sell_leverage)
        except Exception as exc:
            if self._is_idempotent_derivatives_config_error(exc):
                return {"retCode": 0, "idempotent": True, "message": str(exc), "result": kwargs}
            raise
        return response

    def create_entry_order(
        self,
        *,
        symbol: str,
        side: str,
        qty: float,
        order_type: str,
        order_link_id: str,
        price: float | None = None,
        time_in_force: str = "GTC",
        position_idx: int = 0,
        reduce_only: bool = False,
        close_on_trigger: bool = False,
        order_intent: str = "",
        take_profit: float = 0.0,
        stop_loss: float = 0.0,
        tpsl_mode: str = "",
        tp_trigger_by: str = "",
        sl_trigger_by: str = "",
        tp_order_type: str = "",
        sl_order_type: str = "",
        tp_limit_price: float = 0.0,
        sl_limit_price: float = 0.0,
    ) -> dict[str, Any]:
        category = self._product_category()
        kwargs: dict[str, Any] = {
            "category": category,
            "symbol": symbol,
            "side": side,
            "orderType": order_type,
            "qty": str(qty),
            "orderLinkId": order_link_id,
            "timeInForce": time_in_force,
        }
        if order_type == "Limit" and price is not None:
            kwargs["price"] = str(price)
        if order_type == "Market" and category == "spot":
            kwargs["marketUnit"] = "baseCoin"
        if category != "spot":
            kwargs["positionIdx"] = int(position_idx)
            kwargs["reduceOnly"] = bool(reduce_only)
            kwargs["closeOnTrigger"] = bool(close_on_trigger)
            if not reduce_only and (take_profit > 0 or stop_loss > 0):
                kwargs["tpslMode"] = tpsl_mode or self.config.derivatives_tpsl_mode
                if take_profit > 0:
                    kwargs["takeProfit"] = str(take_profit)
                    kwargs["tpTriggerBy"] = tp_trigger_by or self.config.derivatives_tp_trigger_by
                    kwargs["tpOrderType"] = tp_order_type or "Market"
                    if tp_limit_price > 0:
                        kwargs["tpLimitPrice"] = str(tp_limit_price)
                if stop_loss > 0:
                    kwargs["stopLoss"] = str(stop_loss)
                    kwargs["slTriggerBy"] = sl_trigger_by or self.config.derivatives_sl_trigger_by
                    kwargs["slOrderType"] = sl_order_type or "Market"
                    if sl_limit_price > 0:
                        kwargs["slLimitPrice"] = str(sl_limit_price)
        elif category == "spot" and order_type == "Limit" and (take_profit > 0 or stop_loss > 0):
            if take_profit > 0:
                kwargs["takeProfit"] = str(take_profit)
                kwargs["tpOrderType"] = tp_order_type or "Market"
                if tp_limit_price > 0:
                    kwargs["tpLimitPrice"] = str(tp_limit_price)
            if stop_loss > 0:
                kwargs["stopLoss"] = str(stop_loss)
                kwargs["slOrderType"] = sl_order_type or "Market"
                if sl_limit_price > 0:
                    kwargs["slLimitPrice"] = str(sl_limit_price)
        return self.place_order(**kwargs)

    def create_take_profit_limit(
        self,
        *,
        symbol: str,
        qty: float,
        price: float,
        order_link_id: str,
        side: str = "Sell",
        position_idx: int = 0,
        reduce_only: bool = True,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "category": self._product_category(),
            "symbol": symbol,
            "side": side,
            "orderType": "Limit",
            "qty": str(qty),
            "price": str(price),
            "timeInForce": "GTC",
            "orderLinkId": order_link_id,
        }
        if self._is_derivatives():
            kwargs["positionIdx"] = int(position_idx)
            kwargs["reduceOnly"] = bool(reduce_only)
        return self.place_order(**kwargs)

    def create_stop_loss_order(
        self,
        *,
        symbol: str,
        qty: float,
        trigger_price: float,
        order_link_id: str,
        side: str = "Sell",
        position_idx: int = 0,
        trigger_by: str = "LastPrice",
        reduce_only: bool = True,
        close_on_trigger: bool = True,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "category": self._product_category(),
            "symbol": symbol,
            "side": side,
            "orderType": "Market",
            "triggerPrice": str(trigger_price),
            "qty": str(qty),
            "orderLinkId": order_link_id,
            "timeInForce": "GTC",
            "triggerBy": trigger_by,
        }
        if self._is_derivatives():
            kwargs["positionIdx"] = int(position_idx)
            kwargs["reduceOnly"] = bool(reduce_only)
            kwargs["closeOnTrigger"] = bool(close_on_trigger)
        else:
            kwargs["orderFilter"] = "StopOrder"
        return self.place_order(**kwargs)

    def create_oco_exit_order(
        self,
        *,
        symbol: str,
        qty: float,
        tp_price: float,
        stop_price: float,
        order_link_id: str,
        side: str = "Sell",
        position_idx: int = 0,
    ) -> dict[str, Any]:
        # Best-effort native spot OCO-style exit: a limit sell at the target
        # with an attached stop loss. If the exchange rejects this shape, the
        # caller should fall back to the synthetic split exit graph.
        kwargs: dict[str, Any] = dict(
            category=self._product_category(),
            symbol=symbol,
            side=side,
            orderType="Limit",
            qty=str(qty),
            price=str(tp_price),
            stopLoss=str(stop_price),
            slOrderType="Market",
            orderLinkId=order_link_id,
            timeInForce="GTC",
        )
        if self._is_derivatives():
            kwargs["positionIdx"] = int(position_idx)
            kwargs["reduceOnly"] = True
            kwargs["closeOnTrigger"] = True
        return self.place_order(**kwargs)

    def create_market_flatten(
        self,
        *,
        symbol: str,
        qty: float,
        order_link_id: str,
        side: str = "Sell",
        position_idx: int = 0,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "category": self._product_category(),
            "symbol": symbol,
            "side": side,
            "orderType": "Market",
            "qty": str(qty),
            "orderLinkId": order_link_id,
            "timeInForce": "IOC",
        }
        if self._is_derivatives():
            kwargs["positionIdx"] = int(position_idx)
            kwargs["reduceOnly"] = True
            kwargs["closeOnTrigger"] = bool(self.config.derivatives_close_on_trigger)
        else:
            kwargs["marketUnit"] = "baseCoin"
        return self.place_order(**kwargs)

    def start_private_streams(
        self,
        *,
        on_order: Callable[[dict[str, Any]], None],
        on_execution: Callable[[dict[str, Any]], None],
        on_wallet: Callable[[dict[str, Any]], None],
    ) -> None:
        if not self.private_ready or not self.config.bybit.use_private_websocket or WebSocket is None:
            return
        self.ws_private = WebSocket(
            testnet=self.config.bybit.testnet,
            channel_type="private",
            demo=self.config.bybit.demo,
            domain=self.config.bybit.api_domain,
            tld=self.config.bybit.api_tld,
            api_key=self.config.bybit.api_key,
            api_secret=self.config.bybit.api_secret,
        )
        self.ws_private.order_stream(callback=on_order)
        self.ws_private.execution_stream(callback=on_execution)
        self.ws_private.wallet_stream(callback=on_wallet)

    def start_public_streams(
        self,
        *,
        symbols: list[str],
        on_ticker: Callable[[dict[str, Any]], None],
        on_kline: Callable[[dict[str, Any]], None],
        interval: str,
    ) -> None:
        if not self.config.bybit.use_public_websocket or WebSocket is None or not symbols:
            return
        stream_signature = (tuple(dict.fromkeys(symbols)), interval)
        if self._public_stream_signature == stream_signature and self._ws_can_reuse(self.ws_public):
            return
        if self.ws_public is not None:
            try:
                self.ws_public.exit()
            except Exception:
                LOGGER.exception("Failed to recycle public websocket")
            finally:
                self.ws_public = None
        try:
            self.ws_public = WebSocket(
                testnet=self.config.bybit.testnet,
                channel_type=self._product_category(),
                demo=self._public_websocket_demo_flag(),
                domain=self.config.bybit.api_domain,
                tld=self.config.bybit.api_tld,
            )
            for symbol in symbols:
                self.ws_public.ticker_stream(symbol=symbol, callback=on_ticker)
                self.ws_public.kline_stream(interval=interval, symbol=symbol, callback=on_kline)
            self._public_stream_signature = stream_signature
        except Exception:
            self.ws_public = None
            self._public_stream_signature = None
            LOGGER.exception("Failed to start Bybit public websocket stream")

    def close_streams(self) -> None:
        for ws in (self.ws_private, self.ws_public):
            if ws is not None:
                try:
                    ws.exit()
                except Exception:
                    LOGGER.exception("Failed to close websocket")
        self.ws_private = None
        self.ws_public = None
        self._public_stream_signature = None
