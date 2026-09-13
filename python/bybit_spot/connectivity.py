from __future__ import annotations

import hashlib
import hmac
import json
import logging
import random
import threading
import time
from collections.abc import Callable, Iterable
from typing import Any

try:
    import websocket
except ImportError:  # pragma: no cover - production dependency guard
    websocket = None  # type: ignore[assignment]


LOGGER = logging.getLogger("po3.bybit")


class ResilientWebSocket:
    """Heartbeat/reconnect wrapper; each successful reconnect re-subscribes."""

    def __init__(
        self,
        *,
        url: str,
        topics: Iterable[str],
        on_payload: Callable[[dict[str, Any]], None],
        on_connected: Callable[[bool], None],
        api_key: str = "",
        api_secret: str = "",
        private: bool = False,
        on_reconnect: Callable[[], None] | None = None,
        app_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.url = url
        self.topics = tuple(dict.fromkeys(topics))
        self.on_payload = on_payload
        self.on_connected = on_connected
        self.api_key = api_key
        self._api_secret = api_secret
        self.private = private
        self.on_reconnect = on_reconnect
        self._app_factory = app_factory
        self._authenticated = not private
        self._ever_connected = False
        self._connected_this_run = False
        self._ws: Any = None
        self._topic_lock = threading.RLock()

    def _send_subscriptions(self, ws: Any) -> None:
        # Bybit limits subscription argument count per request. Ten keeps both
        # public and private connections below the documented boundary.
        with self._topic_lock:
            topics = self.topics
        for offset in range(0, len(topics), 10):
            ws.send(json.dumps({"op": "subscribe", "args": list(topics[offset : offset + 10])}))

    def _on_open(self, ws: Any) -> None:
        self._ws = ws
        self._authenticated = not self.private
        if self.private:
            if not self.api_key or not self._api_secret:
                raise RuntimeError("private_websocket_credentials_missing")
            expires = int((time.time() + 10) * 1000)
            signature = hmac.new(
                self._api_secret.encode("utf-8"),
                f"GET/realtime{expires}".encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            ws.send(json.dumps({"op": "auth", "args": [self.api_key, expires, signature]}))
            return
        self._send_subscriptions(ws)
        self._connected_this_run = True
        self.on_connected(True)
        if self._ever_connected and self.on_reconnect:
            self.on_reconnect()
        self._ever_connected = True

    def _on_message(self, ws: Any, raw: str) -> None:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            LOGGER.warning("bybit_websocket_invalid_json")
            return
        if not isinstance(payload, dict):
            return
        if payload.get("op") == "auth":
            if payload.get("success") is True or int(payload.get("retCode", -1)) == 0:
                self._authenticated = True
                self._send_subscriptions(ws)
                self._connected_this_run = True
                self.on_connected(True)
                if self._ever_connected and self.on_reconnect:
                    self.on_reconnect()
                self._ever_connected = True
            else:
                self.on_connected(False)
                ws.close()
            return
        if payload.get("op") in {"subscribe", "unsubscribe", "pong"}:
            return
        self.on_payload(payload)

    def _on_close(self, _ws: Any, _status: Any = None, _message: Any = None) -> None:
        self._ws = None
        self._authenticated = not self.private
        self.on_connected(False)

    def _on_error(self, _ws: Any, error: Any) -> None:
        # Never stringify transport objects that may embed request headers.
        LOGGER.warning("bybit_websocket_error type=%s", type(error).__name__)

    def update_topics(self, topics: Iterable[str]) -> None:
        updated = tuple(dict.fromkeys(topics))
        with self._topic_lock:
            previous = set(self.topics)
            self.topics = updated
            current = set(updated)
        ws = self._ws
        if ws is None or not self._authenticated:
            return
        removed = sorted(previous - current)
        added = sorted(current - previous)
        for op, values in (("unsubscribe", removed), ("subscribe", added)):
            for offset in range(0, len(values), 10):
                ws.send(json.dumps({"op": op, "args": values[offset : offset + 10]}))

    def close(self) -> None:
        ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def run(self, stop_event: threading.Event) -> None:
        if websocket is None and self._app_factory is None:
            raise RuntimeError("websocket_client_dependency_missing")
        factory = self._app_factory or websocket.WebSocketApp
        attempt = 0
        while not stop_event.is_set():
            self._connected_this_run = False
            app = factory(
                self.url,
                on_open=self._on_open,
                on_message=self._on_message,
                on_close=self._on_close,
                on_error=self._on_error,
            )
            self._ws = app
            try:
                app.run_forever(ping_interval=20, ping_timeout=10)
            except Exception as exc:
                LOGGER.warning("bybit_websocket_loop_error type=%s", type(exc).__name__)
            finally:
                self._on_close(app)
            if stop_event.is_set():
                break
            if self._connected_this_run:
                attempt = 0
            delay = min(30.0, 0.5 * (2**min(attempt, 6))) + random.uniform(0, 0.25)
            stop_event.wait(delay)
            if not self._connected_this_run:
                attempt += 1
