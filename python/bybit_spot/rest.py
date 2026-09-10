from __future__ import annotations

import hashlib
import hmac
import json
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any


class BybitAPIError(RuntimeError):
    def __init__(self, code: int | str, message: str, *, retryable: bool = False) -> None:
        super().__init__(f"bybit_api_error:{code}:{message}")
        self.code = code
        self.retryable = retryable


class BybitDeadlineExceeded(TimeoutError):
    pass


class BybitRestClient:
    """Minimal V5 REST client with bounded retries and one absolute deadline."""

    RETRYABLE_CODES = {10000, 10006, 10016, 10018}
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

        absolute = deadline if deadline is not None else self._monotonic() + self.timeout_sec
        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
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
            try:
                with self._opener(request, timeout=max(0.05, remaining)) as response:
                    raw = response.read()
                    status = int(getattr(response, "status", 200))
                if status == 429 or status >= 500:
                    raise BybitAPIError(status, "http_retryable", retryable=True)
                decoded = json.loads(raw.decode("utf-8"))
                if not isinstance(decoded, dict):
                    raise BybitAPIError("JSON", "response_not_object")
                code = int(decoded.get("retCode", 0))
                if code != 0:
                    raise BybitAPIError(
                        code,
                        str(decoded.get("retMsg", "unknown")),
                        retryable=code in self.RETRYABLE_CODES,
                    )
                return decoded
            except urllib.error.HTTPError as exc:
                last_error = BybitAPIError(
                    exc.code,
                    "http_error",
                    retryable=exc.code == 429 or exc.code >= 500,
                )
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = exc
            except BybitAPIError as exc:
                last_error = exc
                if not exc.retryable:
                    raise
            if attempt >= self.retries:
                break
            remaining = absolute - self._monotonic()
            if remaining <= 0:
                break
            backoff = min(2.0, 0.20 * (2**attempt)) + random.uniform(0, 0.05)
            self._sleeper(min(backoff, max(0.0, remaining)))
        if self._monotonic() >= absolute:
            raise BybitDeadlineExceeded(f"deadline_exceeded:{method}:{path}") from last_error
        if isinstance(last_error, Exception):
            raise last_error
        raise BybitAPIError("UNKNOWN", "request_failed")

    @staticmethod
    def result_list(response: Mapping[str, Any]) -> list[dict[str, Any]]:
        result = response.get("result")
        if not isinstance(result, Mapping):
            raise BybitAPIError("SCHEMA", "result_missing")
        rows = result.get("list")
        if not isinstance(rows, list):
            raise BybitAPIError("SCHEMA", "result_list_missing")
        return [row for row in rows if isinstance(row, dict)]

    def instruments(self) -> list[dict[str, Any]]:
        output: list[dict[str, Any]] = []
        cursor = ""
        while True:
            params: dict[str, Any] = {"category": "spot", "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            response = self.request("GET", "/v5/market/instruments-info", params)
            output.extend(self.result_list(response))
            result = response.get("result", {})
            cursor = str(result.get("nextPageCursor", "")) if isinstance(result, Mapping) else ""
            if not cursor:
                return output

    def tickers(self) -> list[dict[str, Any]]:
        return self.result_list(self.request("GET", "/v5/market/tickers", {"category": "spot"}))

    def klines(
        self,
        symbol: str,
        *,
        interval: str = "1",
        limit: int = 1000,
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> list[list[str]]:
        params: dict[str, Any] = {
            "category": "spot",
            "symbol": symbol,
            "interval": interval,
            "limit": min(1000, max(1, limit)),
            "start": start_ms,
            "end": end_ms,
        }
        response = self.request("GET", "/v5/market/kline", params)
        rows = self.result_list(response)
        # result_list intentionally filters dicts, while kline rows are arrays.
        if rows:
            raise BybitAPIError("SCHEMA", "kline_rows_not_arrays")
        raw = response.get("result", {}).get("list", [])
        if not isinstance(raw, list) or any(not isinstance(row, list) for row in raw):
            raise BybitAPIError("SCHEMA", "kline_list_invalid")
        return raw

    def wallet_balance(self) -> dict[str, Any]:
        response = self.request(
            "GET", "/v5/account/wallet-balance", {"accountType": "UNIFIED"}, private=True
        )
        rows = self.result_list(response)
        if len(rows) != 1:
            raise BybitAPIError("SCHEMA", "unified_wallet_row_missing")
        return rows[0]

    def open_orders(self, *, symbol: str | None = None, order_filter: str | None = None) -> list[dict[str, Any]]:
        return self._private_pages(
            "/v5/order/realtime",
            {"category": "spot", "symbol": symbol, "orderFilter": order_filter, "limit": 50},
        )

    def order_history(self, *, start_ms: int | None = None) -> list[dict[str, Any]]:
        return self._private_pages(
            "/v5/order/history", {"category": "spot", "startTime": start_ms, "limit": 50}
        )

    def executions(self, *, start_ms: int | None = None) -> list[dict[str, Any]]:
        return self._private_pages(
            "/v5/execution/list", {"category": "spot", "startTime": start_ms, "limit": 100}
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
