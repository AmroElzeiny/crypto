from __future__ import annotations

from typing import Any, Mapping

import pytest

from bybit_spot.config import BybitConfig, ExecutionVenue
from bybit_spot.rest import BybitRestClient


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


def test_rest_spot_boundary_rejects_derivative_fields_before_network() -> None:
    client = BybitRestClient(base_url="https://example.invalid")
    with pytest.raises(ValueError, match="derivative_or_margin_fields_forbidden"):
        client.place_spot_order({"category": "spot", "side": "Buy", "positionIdx": 1})
    with pytest.raises(ValueError, match="category_must_be_spot"):
        client.place_spot_order({"category": "linear", "side": "Buy"})
