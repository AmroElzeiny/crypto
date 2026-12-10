from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

from .failure_taxonomy import FailureRecord, classify, classify_response
from .retry_policy import SAFE_METHODS, decide

LOGGER = logging.getLogger("po3.bybit")


class BybitAPIError(RuntimeError):
    def __init__(
        self,
        code: int | str,
        message: str,
        *,
        retryable: bool = False,
        failure: FailureRecord | None = None,
    ) -> None:
        super().__init__(f"bybit_api_error:{code}:{message}")
        self.code = code
        self.retryable = retryable
        #: Part 2 §9 classification of the failure that produced this error --
        #: category, domain and the raw venue evidence.  ``None`` only for
        #: errors raised before any call was made (local schema checks).
        self.failure = failure


def _header_map(headers: Any) -> dict[str, str] | None:
    """Response headers as a plain mapping, whatever object carried them."""

    if headers is None:
        return None
    items = getattr(headers, "items", None)
    if not callable(items):
        return None
    try:
        return {str(key): str(value) for key, value in items()}
    except Exception:  # noqa: BLE001 - a header object that cannot be read states nothing
        return None


def _http_error_body(exc: urllib.error.HTTPError) -> tuple[int | None, str]:
    """The ``retCode``/``retMsg`` an HTTP error carried, when it carried one."""

    try:
        raw = exc.read()
        decoded = json.loads(raw.decode("utf-8")) if raw else None
    except Exception:  # noqa: BLE001 - a non-JSON error body is simply not a Bybit verdict
        return None, ""
    if not isinstance(decoded, dict):
        return None, ""
    try:
        code = int(decoded.get("retCode"))
    except (TypeError, ValueError):
        return None, ""
    return (code if code != 0 else None), str(decoded.get("retMsg", "") or "")


def _transport_kind(exc: BaseException) -> str:
    """Name a transport failure from its type, never from its message text."""

    if isinstance(exc, TimeoutError):
        return "timeout"
    reason = getattr(exc, "reason", None)
    if isinstance(exc, urllib.error.URLError) and isinstance(reason, TimeoutError):
        return "timeout"
    return "connection"


class BybitDeadlineExceeded(TimeoutError):
    pass


class BybitRestClient:
    """Minimal V5 REST client with bounded retries and one absolute deadline.

    Every failure is classified by ``failure_taxonomy`` and every repeat is
    decided by ``retry_policy`` (Part 2 §9): a read is repeated freely, a write
    only when it carries its own identity or the venue refused to admit it.
    """

    #: Write paths whose body carries the request's own identity.  Bybit
    #: refuses a second create under an ``orderLinkId`` it has already seen, so
    #: resubmitting the same body cannot open a second order -- it either lands
    #: once or is answered as a duplicate.  Amend and cancel are deliberately
    #: absent: their ``orderLinkId`` names the *target* order, not the request,
    #: and the venue does not deduplicate them.  A cancel that timed out but
    #: landed would be answered "order not found" on resubmission and read as a
    #: rejection, so an ambiguous amend or cancel is surfaced to the caller for
    #: reconciliation instead of being sent again.
    IDEMPOTENCY_KEY_FIELD: Mapping[str, str] = {"/v5/order/create": "orderLinkId"}
    #: The least time one more attempt can take (the opener's timeout floor).
    MIN_ATTEMPT_COST_SEC = 0.05
    FORBIDDEN_SPOT_FIELDS = {
        "positionIdx",
        "reduceOnly",
        "closeOnTrigger",
        "leverage",
        "marginMode",
        "riskId",
    }

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str = "",
        api_secret: str = "",
        timeout_sec: float = 8.0,
        retries: int = 3,
        recv_window_ms: int = 5_000,
        opener: Callable[..., Any] = urllib.request.urlopen,
        monotonic: Callable[[], float] = time.monotonic,
        wall_time: Callable[[], float] = time.time,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self._api_secret = api_secret
        self.timeout_sec = max(0.1, float(timeout_sec))
        self.retries = max(0, int(retries))
        self.recv_window_ms = int(recv_window_ms)
        self._opener = opener
        self._monotonic = monotonic
        self._wall_time = wall_time
        self._sleeper = sleeper

    def _signed_headers(self, payload: str) -> dict[str, str]:
        if not self.api_key or not self._api_secret:
            raise BybitAPIError("AUTH", "credentials_missing")
        timestamp = str(int(self._wall_time() * 1000))
        material = timestamp + self.api_key + str(self.recv_window_ms) + payload
        signature = hmac.new(
            self._api_secret.encode("utf-8"), material.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        return {
            "X-BAPI-API-KEY": self.api_key,
            "X-BAPI-SIGN": signature,
            "X-BAPI-TIMESTAMP": timestamp,
            "X-BAPI-RECV-WINDOW": str(self.recv_window_ms),
        }

    def request(
        self,
        method: str,
        path: str,
        params: Mapping[str, Any] | None = None,
        *,
        private: bool = False,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        method = method.upper()
        clean = {key: value for key, value in dict(params or {}).items() if value is not None}
        query = urllib.parse.urlencode(sorted(clean.items()), doseq=True)
        body = b""
        signing_payload = query
        url = self.base_url + path
        if method == "GET" and query:
            url += "?" + query
        elif method != "GET":
            signing_payload = json.dumps(clean, separators=(",", ":"), ensure_ascii=False)
            body = signing_payload.encode("utf-8")

        idempotency_key = self.idempotency_key(method, path, clean)
        # Seeds the backoff jitter: the same request sleeps the same way on a
        # replay, two different requests decorrelate.  Carries no credential.
        identity = f"{method}|{path}|{idempotency_key or signing_payload}"
        absolute = deadline if deadline is not None else self._monotonic() + self.timeout_sec
        max_attempts = self.retries + 1
        last_error: BaseException | None = None
        attempt = 0
        while True:
            remaining = absolute - self._monotonic()
            if remaining <= 0:
                raise BybitDeadlineExceeded(f"deadline_exceeded:{method}:{path}") from last_error
            headers = {"Accept": "application/json", "Content-Type": "application/json"}
            if private:
                headers.update(self._signed_headers(signing_payload))
            request = urllib.request.Request(
                url,
                data=body if method != "GET" else None,
                headers=headers,
                method=method,
            )
            response_headers: dict[str, str] | None = None
            cause: BaseException | None = None
            try:
                with self._opener(request, timeout=max(0.05, remaining)) as response:
                    raw = response.read()
                    status = int(getattr(response, "status", 200))
                    response_headers = _header_map(getattr(response, "headers", None))
                if status == 429 or status >= 500:
                    failure = classify(http_status=status, detail="http_status_without_business_verdict")
                    error: BaseException = BybitAPIError(
                        status, "http_retryable", retryable=failure.retryable, failure=failure
                    )
                else:
                    decoded = json.loads(raw.decode("utf-8"))
                    if not isinstance(decoded, dict):
                        failure = classify(detail="response_not_object")
                        error = BybitAPIError("JSON", "response_not_object", failure=failure)
                    else:
                        refused = classify_response(decoded, http_status=status)
                        if refused is None:
                            return decoded
                        failure = refused
                        error = BybitAPIError(
                            failure.ret_code if failure.ret_code is not None else "RETCODE",
                            str(decoded.get("retMsg", "unknown")),
                            retryable=failure.retryable,
                            failure=failure,
                        )
            except urllib.error.HTTPError as exc:
                response_headers = _header_map(getattr(exc, "headers", None))
                ret_code, ret_msg = _http_error_body(exc)
                failure = classify(ret_code=ret_code, http_status=exc.code, detail=ret_msg or "http_error")
                error = BybitAPIError(
                    ret_code if ret_code is not None else exc.code,
                    ret_msg or "http_error",
                    retryable=failure.retryable,
                    failure=failure,
                )
                cause = exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                failure = classify(error_kind=_transport_kind(exc), detail=type(exc).__name__)
                error = exc
                try:
                    # The transport exception keeps its type -- callers resolve
                    # an ambiguous write by catching OSError -- and carries the
                    # classification alongside.
                    exc.bybit_failure = failure  # type: ignore[attr-defined]
                except AttributeError:
                    pass

            decision = decide(
                failure,
                method=method,
                attempt=attempt,
                max_attempts=max_attempts,
                idempotency_key=idempotency_key,
                headers=response_headers,
                now_ms=self._wall_time() * 1000.0,
                remaining_sec=absolute - self._monotonic(),
                min_attempt_cost_sec=self.MIN_ATTEMPT_COST_SEC,
                identity=identity,
            )
            LOGGER.warning(
                failure.log_line(action="retry" if decision.retry else "raise", path=path, method=method)
            )
            (LOGGER.info if decision.retry else LOGGER.warning)(decision.log_line(method=method, path=path))
            last_error = error
            if decision.retry:
                self._sleeper(decision.wait_sec)
                attempt += 1
                continue
            if failure.retryable and self._monotonic() >= absolute:
                raise BybitDeadlineExceeded(f"deadline_exceeded:{method}:{path}") from error
            if cause is not None:
                raise error from cause
            raise error

    @classmethod
    def idempotency_key(cls, method: str, path: str, params: Mapping[str, Any]) -> str:
        """The identity that makes resending this exact write harmless, or ``""``."""

        if method.upper() in SAFE_METHODS:
            return ""
        field = cls.IDEMPOTENCY_KEY_FIELD.get(path)
        if not field:
            return ""
        return str(params.get(field) or "")

    @staticmethod
    def result_list(response: Mapping[str, Any]) -> list[dict[str, Any]]:
        result = response.get("result")
        if not isinstance(result, Mapping):
            raise BybitAPIError("SCHEMA", "result_missing")
        rows = result.get("list")
        if not isinstance(rows, list):
            raise BybitAPIError("SCHEMA", "result_list_missing")
        return [row for row in rows if isinstance(row, dict)]

    def instruments(self, *, category: str = "spot") -> list[dict[str, Any]]:
        output: list[dict[str, Any]] = []
        cursor = ""
        seen: set[str] = set()
        while True:
            params: dict[str, Any] = {"category": category, "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            response = self.request("GET", "/v5/market/instruments-info", params)
            output.extend(self.result_list(response))
            result = response.get("result", {})
            cursor = str(result.get("nextPageCursor", "")) if isinstance(result, Mapping) else ""
            if not cursor:
                return output
            if cursor in seen:
                raise BybitAPIError("SCHEMA", "instrument_pagination_not_progressing")
            seen.add(cursor)

    def tickers(self) -> list[dict[str, Any]]:
        return self.result_list(self.request("GET", "/v5/market/tickers", {"category": "spot"}))

    def ticker(self, symbol: str) -> dict[str, Any]:
        rows = self.result_list(
            self.request("GET", "/v5/market/tickers", {"category": "spot", "symbol": symbol})
        )
        if not rows:
            raise BybitAPIError("SCHEMA", f"ticker_missing:{symbol}")
        return rows[0]

    def instrument(self, symbol: str) -> dict[str, Any]:
        rows = self.result_list(
            self.request("GET", "/v5/market/instruments-info", {"category": "spot", "symbol": symbol})
        )
        if not rows:
            raise BybitAPIError("SCHEMA", f"instrument_missing:{symbol}")
        return rows[0]

    def orderbook(self, symbol: str, *, limit: int = 1, timeout_sec: float | None = None) -> dict[str, Any]:
        """Public Spot order book: ``{"b": [[price, size], ...], "a": [...], "ts": ms}``."""

        deadline = self._monotonic() + max(0.1, float(timeout_sec)) if timeout_sec else None
        response = self.request(
            "GET",
            "/v5/market/orderbook",
            {"category": "spot", "symbol": symbol, "limit": min(200, max(1, int(limit)))},
            deadline=deadline,
        )
        result = response.get("result")
        if (
            not isinstance(result, Mapping)
            or not isinstance(result.get("b"), list)
            or not isinstance(result.get("a"), list)
        ):
            raise BybitAPIError("SCHEMA", f"orderbook_missing:{symbol}")
        if not result["b"] or not result["a"]:
            raise BybitAPIError("SCHEMA", f"orderbook_empty:{symbol}")
        return dict(result)

    def klines(
        self,
        symbol: str,
        *,
        interval: str = "1",
        limit: int = 1000,
        start_ms: int | None = None,
        end_ms: int | None = None,
        timeout_sec: float | None = None,
        category: str = "spot",
    ) -> list[list[str]]:
        params: dict[str, Any] = {
            "category": category,
            "symbol": symbol,
            "interval": interval,
            "limit": min(1000, max(1, limit)),
            "start": start_ms,
            "end": end_ms,
        }
        # A per-call deadline bounds every retry of this one page together.
        deadline = self._monotonic() + max(0.1, float(timeout_sec)) if timeout_sec else None
        response = self.request("GET", "/v5/market/kline", params, deadline=deadline)
        rows = self.result_list(response)
        # result_list intentionally filters dicts, while kline rows are arrays.
        if rows:
            raise BybitAPIError("SCHEMA", "kline_rows_not_arrays")
        raw = response.get("result", {}).get("list", [])
        if not isinstance(raw, list) or any(not isinstance(row, list) for row in raw):
            raise BybitAPIError("SCHEMA", "kline_list_invalid")
        result = response["result"]
        if result.get("category", category) != category or result.get("symbol", symbol) != symbol:
            raise BybitAPIError("SCHEMA", "kline_identity_mismatch")
        return raw

    def wallet_balance(self) -> dict[str, Any]:
        response = self.request(
            "GET", "/v5/account/wallet-balance", {"accountType": "UNIFIED"}, private=True
        )
        rows = self.result_list(response)
        if len(rows) != 1:
            raise BybitAPIError("SCHEMA", "unified_wallet_row_missing")
        return rows[0]

    def fee_rates(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        """The account's **actual** Spot maker/taker rates.

        Part 2 §3 forbids hardcoding a fee rate into the cost model.  The
        endpoint is authenticated and account-specific: VIP tier, fee coupons
        and per-symbol overrides all land here, and none of them is derivable
        from public data.  Rows are ``{symbol, makerFeeRate, takerFeeRate}``;
        without ``symbol`` Bybit returns the whole Spot fee table.
        """

        return self._private_pages(
            "/v5/account/fee-rate", {"category": "spot", "symbol": symbol}
        )

    def open_orders(self, *, symbol: str | None = None, order_filter: str | None = None) -> list[dict[str, Any]]:
        return self._private_pages(
            "/v5/order/realtime",
            {"category": "spot", "symbol": symbol, "orderFilter": order_filter, "limit": 50},
        )

    def order_history(
        self,
        *,
        symbol: str | None = None,
        start_ms: int | None = None,
        order_filter: str | None = None,
    ) -> list[dict[str, Any]]:
        return self._private_pages(
            "/v5/order/history",
            {
                "category": "spot",
                "symbol": symbol,
                "startTime": start_ms,
                "orderFilter": order_filter,
                "limit": 50,
            },
        )

    def executions(
        self, *, symbol: str | None = None, start_ms: int | None = None
    ) -> list[dict[str, Any]]:
        return self._private_pages(
            "/v5/execution/list",
            {"category": "spot", "symbol": symbol, "startTime": start_ms, "limit": 100},
        )

    def _private_pages(self, path: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        output: list[dict[str, Any]] = []
        cursor = ""
        seen: set[str] = set()
        while True:
            page = dict(params)
            if cursor:
                page["cursor"] = cursor
            response = self.request("GET", path, page, private=True)
            output.extend(self.result_list(response))
            result = response.get("result", {})
            next_cursor = str(result.get("nextPageCursor", "")) if isinstance(result, Mapping) else ""
            if not next_cursor:
                return output
            if next_cursor in seen:
                raise BybitAPIError("SCHEMA", "private_pagination_not_progressing")
            seen.add(next_cursor)
            cursor = next_cursor

    def place_spot_order(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        clean = dict(payload)
        forbidden = sorted(self.FORBIDDEN_SPOT_FIELDS.intersection(clean))
        if forbidden:
            raise ValueError("derivative_or_margin_fields_forbidden:" + ",".join(forbidden))
        if clean.get("category") != "spot":
            raise ValueError("category_must_be_spot")
        if clean.get("side") not in {"Buy", "Sell"}:
            raise ValueError("invalid_spot_side")
        try:
            leverage_flag = int(clean.get("isLeverage", 0))
        except (TypeError, ValueError) as exc:
            raise ValueError("spot_leverage_flag_invalid") from exc
        if leverage_flag != 0:
            raise ValueError("spot_borrowing_forbidden")
        # Be explicit even though Bybit defaults this field to zero.  No caller
        # can accidentally inherit an account-side margin setting.
        clean["isLeverage"] = 0
        return self.request("POST", "/v5/order/create", clean, private=True)

    def amend_spot_order(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        clean = dict(payload)
        if clean.get("category") != "spot":
            raise ValueError("category_must_be_spot")
        return self.request("POST", "/v5/order/amend", clean, private=True)

    def cancel_spot_order(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        clean = dict(payload)
        if clean.get("category") != "spot":
            raise ValueError("category_must_be_spot")
        return self.request("POST", "/v5/order/cancel", clean, private=True)
