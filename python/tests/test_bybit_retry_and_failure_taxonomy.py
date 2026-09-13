"""Part 2 §9 -- precise failure categories and a retry policy that cannot double a write.

Three layers are pinned here:

* ``failure_taxonomy`` is a closed vocabulary (nine categories, five domains)
  and agrees with the code sets the execution layer acts on;
* ``retry_policy.decide`` refuses to resend a write that carries no identity
  unless the venue proved it never admitted it, honours the venue's own stated
  wait, and never sleeps past the deadline;
* ``BybitRestClient.request`` is actually governed by both -- driven through a
  scripted opener, counting the calls that reach the wire.
"""

from __future__ import annotations

import inspect
import io
import json
import logging
import urllib.error
from typing import Any

import pytest

from bybit_spot import failure_taxonomy as ft
from bybit_spot import retry_policy as rp
from bybit_spot import rest as rest_module
from bybit_spot.execution import BybitSpotExecutionAdapter as SpotExecution
from bybit_spot.rest import BybitAPIError, BybitDeadlineExceeded, BybitRestClient


# --------------------------------------------------------------------------
# taxonomy
# --------------------------------------------------------------------------


def test_taxonomy_is_closed_nine_categories_in_five_domains() -> None:
    assert len(ft.CATEGORIES) == 9 and len(set(ft.CATEGORIES)) == 9
    assert len(ft.DOMAINS) == 5 and len(set(ft.DOMAINS)) == 5
    assert set(ft.CATEGORY_DOMAIN) == set(ft.CATEGORIES)
    assert set(ft.CATEGORY_RETRYABLE) == set(ft.CATEGORIES)
    assert set(ft.CATEGORY_DOMAIN.values()) == set(ft.DOMAINS), "every domain owns a category"
    for table in (ft.RET_CODE_CATEGORY, ft.HTTP_STATUS_CATEGORY, ft.ERROR_KIND_CATEGORY):
        assert set(table.values()) <= set(ft.CATEGORIES)


def test_only_transport_and_admission_failures_are_retryable() -> None:
    retryable = {c for c, r in ft.CATEGORY_RETRYABLE.items() if r}
    assert {ft.CATEGORY_DOMAIN[c] for c in retryable} == {ft.DOMAIN_TRANSPORT, ft.DOMAIN_ADMISSION}
    assert not ft.CATEGORY_RETRYABLE[ft.DUPLICATE_IDEMPOTENT_KEY]


@pytest.mark.parametrize(
    "code, category, domain",
    [
        (170131, ft.INSUFFICIENT_BALANCE, ft.DOMAIN_VENUE_REJECTION),
        (10006, ft.RATE_LIMITED, ft.DOMAIN_ADMISSION),
        (170141, ft.DUPLICATE_IDEMPOTENT_KEY, ft.DOMAIN_VENUE_REJECTION),
        (170213, ft.ORDER_NOT_FOUND, ft.DOMAIN_VENUE_REJECTION),
        (10003, ft.AUTH_REJECTED, ft.DOMAIN_AUTHORIZATION),
        (170140, ft.REQUEST_CONTRACT_REJECTED, ft.DOMAIN_LOCAL_CONTRACT),
        (10016, ft.VENUE_UNAVAILABLE, ft.DOMAIN_TRANSPORT),
    ],
)
def test_known_ret_codes_classify_to_their_category(code: int, category: str, domain: str) -> None:
    record = ft.classify(ret_code=code)
    assert (record.category, record.domain, record.mapped, record.ret_code) == (category, domain, True, code)


def test_an_unmapped_ret_code_fails_closed_and_says_it_was_not_understood() -> None:
    record = ft.classify(ret_code=987654)
    assert record.category == ft.REQUEST_CONTRACT_REJECTED
    assert record.mapped is False and record.retryable is False
    assert record.detail == "unmapped_ret_code:987654"
    assert "mapped=false" in record.log_line(action="raise")


def test_body_ret_code_outranks_the_http_status() -> None:
    record = ft.classify(ret_code=10006, http_status=429)
    assert record.category == ft.RATE_LIMITED and record.ret_code == 10006 and record.http_status == 429


def test_http_403_and_401_are_terminal_authorization_failures() -> None:
    for status in (401, 403):
        record = ft.classify(http_status=status)
        assert record.category == ft.AUTH_REJECTED and not record.retryable


def test_taxonomy_agrees_with_the_codes_execution_acts_on() -> None:
    def ints(values: Any) -> set[int]:
        return {int(v) for v in values}

    duplicates = {c for c, cat in ft.RET_CODE_CATEGORY.items() if cat == ft.DUPLICATE_IDEMPOTENT_KEY}
    assert duplicates == ints(SpotExecution.DUPLICATE_REQUEST_CODES)
    for code in ints(SpotExecution.INSUFFICIENT_BALANCE_CODES):
        assert ft.RET_CODE_CATEGORY[code] == ft.INSUFFICIENT_BALANCE
    for code in ints(SpotExecution.ORDER_NOT_FOUND_CODES):
        assert ft.RET_CODE_CATEGORY[code] == ft.ORDER_NOT_FOUND


def test_classify_response_is_none_for_success_only() -> None:
    assert ft.classify_response({"retCode": 0}) is None
    assert ft.classify_response({"retCode": 170131, "retMsg": "Insufficient balance."}).category == (
        ft.INSUFFICIENT_BALANCE
    )


# --------------------------------------------------------------------------
# retry policy
# --------------------------------------------------------------------------

TIMEOUT = ft.classify(error_kind="timeout")
RATE = ft.classify(ret_code=10006)


def test_a_keyless_write_is_never_resent_after_an_ambiguous_failure() -> None:
    for failure in (TIMEOUT, ft.classify(error_kind="connection"), ft.classify(http_status=502)):
        decision = rp.decide(failure, method="POST", attempt=0, max_attempts=99, remaining_sec=1e9)
        assert decision.retry is False
        assert decision.reason == rp.REASON_WRITE_WITHOUT_KEY


def test_a_keyed_write_is_resent_after_an_ambiguous_failure() -> None:
    decision = rp.decide(TIMEOUT, method="POST", attempt=0, idempotency_key="p3eabc", remaining_sec=10)
    assert decision.retry is True and decision.reason == rp.REASON_RETRY_TRANSPORT and decision.idempotent


def test_a_keyless_write_refused_at_admission_may_be_resent() -> None:
    decision = rp.decide(RATE, method="POST", attempt=0, remaining_sec=10)
    assert decision.retry is True and decision.reason == rp.REASON_RETRY_RATE_LIMIT
    assert decision.idempotent is False


def test_rate_limit_waits_for_the_venue_stated_reset() -> None:
    now_ms = 1_700_000_000_000.0
    decision = rp.decide(
        RATE,
        method="GET",
        attempt=0,
        headers={"x-bapi-limit-reset-timestamp": str(int(now_ms + 1500))},
        now_ms=now_ms,
        remaining_sec=10,
    )
    assert decision.retry and decision.wait_source == "venue_rate_limit_reset_header"
    assert decision.wait_sec == pytest.approx(1.5)


def test_retry_after_is_honoured_when_no_reset_header_exists() -> None:
    decision = rp.decide(RATE, method="GET", attempt=0, headers={"Retry-After": "3"}, remaining_sec=10)
    assert decision.wait_sec == pytest.approx(3.0) and decision.wait_source == "venue_retry_after_header"


def test_a_wait_that_does_not_fit_the_deadline_is_refused() -> None:
    now_ms = 1_700_000_000_000.0
    decision = rp.decide(
        RATE,
        method="GET",
        attempt=0,
        headers={"X-Bapi-Limit-Reset-Timestamp": str(int(now_ms + 5000))},
        now_ms=now_ms,
        remaining_sec=2.0,
    )
    assert decision.retry is False and decision.reason == rp.REASON_DEADLINE


def test_budget_and_duplicate_refusals_are_named() -> None:
    assert rp.decide(TIMEOUT, method="GET", attempt=3, max_attempts=4).reason == rp.REASON_BUDGET_EXHAUSTED
    duplicate = ft.classify(ret_code=170141)
    assert rp.decide(duplicate, method="POST", attempt=0, idempotency_key="k").reason == (
        rp.REASON_DUPLICATE_IS_PRESENCE
    )
    assert rp.decide(ft.classify(ret_code=170131), method="GET", attempt=0).reason == rp.REASON_NOT_RETRYABLE


def test_backoff_jitter_is_replay_deterministic_and_identity_dependent() -> None:
    first = [rp.backoff_sec(a, identity="req-A") for a in range(4)]
    assert first == [rp.backoff_sec(a, identity="req-A") for a in range(4)]
    assert first != [rp.backoff_sec(a, identity="req-B") for a in range(4)]
    for attempt, value in enumerate(first):
        base = min(rp.DEFAULT_BACKOFF_MAX_SEC, rp.DEFAULT_BACKOFF_INITIAL_SEC * 2**attempt)
        assert base <= value <= base * 1.25


# --------------------------------------------------------------------------
# the REST client is actually governed by both
# --------------------------------------------------------------------------


class _Response:
    def __init__(self, status: int, body: Any, headers: dict[str, str] | None = None) -> None:
        self.status = status
        self._raw = json.dumps(body).encode("utf-8")
        self.headers = headers or {}

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False


class _Harness:
    """A scripted opener with a fake clock: every outcome is chosen in advance."""

    def __init__(self, outcomes: list[Any], *, retries: int = 3, timeout_sec: float = 8.0) -> None:
        self.outcomes = list(outcomes)
        self.sent: list[tuple[str, str]] = []
        self.sleeps: list[float] = []
        self.now = 0.0
        self.client = BybitRestClient(
            base_url="https://example.invalid",
            api_key="unit-test-key",
            api_secret="unit-test-secret",
            timeout_sec=timeout_sec,
            retries=retries,
            opener=self._open,
            monotonic=lambda: self.now,
            wall_time=lambda: 1_700_000_000.0 + self.now,
            sleeper=self._sleep,
        )

    def _open(self, request: Any, timeout: float) -> Any:
        self.sent.append((request.get_method(), request.full_url))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def _sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


OK = {"retCode": 0, "retMsg": "OK", "result": {"orderId": "1", "orderLinkId": "p3e"}}


def _create(link: str | None = "p3eunit") -> dict[str, Any]:
    body = {"category": "spot", "symbol": "BTCUSDT", "side": "Buy", "orderType": "Market", "qty": "1"}
    if link is not None:
        body["orderLinkId"] = link
    return body


def test_rest_client_no_longer_imports_a_random_source() -> None:
    assert "import random" not in inspect.getsource(rest_module)
    assert not hasattr(BybitRestClient, "RETRYABLE_CODES"), "one retry vocabulary, not two"


def test_a_timed_out_cancel_reaches_the_wire_exactly_once() -> None:
    harness = _Harness([TimeoutError("timed out")] * 4)
    with pytest.raises(TimeoutError) as caught:
        harness.client.cancel_spot_order({"category": "spot", "symbol": "BTCUSDT", "orderLinkId": "p3eunit"})
    assert len(harness.sent) == 1 and harness.sleeps == []
    assert caught.value.bybit_failure.category == ft.TRANSPORT_TIMEOUT  # type: ignore[attr-defined]


def test_a_keyless_create_after_a_5xx_reaches_the_wire_exactly_once() -> None:
    harness = _Harness([_Response(502, {})] * 4)
    with pytest.raises(BybitAPIError) as caught:
        harness.client.place_spot_order(_create(link=None))
    assert len(harness.sent) == 1
    assert caught.value.failure is not None and caught.value.failure.category == ft.VENUE_UNAVAILABLE
    assert caught.value.retryable is True, "ambiguous: the execution layer must reconcile it"


def test_a_keyed_create_is_resent_after_a_timeout_and_succeeds() -> None:
    harness = _Harness([TimeoutError("timed out"), _Response(200, OK)])
    assert harness.client.place_spot_order(_create())["retCode"] == 0
    assert [m for m, _ in harness.sent] == ["POST", "POST"]
    assert len(harness.sleeps) == 1
    # The wait is the policy's deterministic backoff for this identity.
    expected = rp.backoff_sec(0, identity=f"POST|/v5/order/create|p3eunit")
    assert harness.sleeps[0] == pytest.approx(expected)


def test_a_resent_create_answered_as_duplicate_surfaces_as_proof_of_presence() -> None:
    harness = _Harness(
        [TimeoutError("timed out"), _Response(200, {"retCode": 170141, "retMsg": "Duplicate clientOrderId"})]
    )
    with pytest.raises(BybitAPIError) as caught:
        harness.client.place_spot_order(_create())
    assert caught.value.code == 170141 and len(harness.sent) == 2
    assert caught.value.failure.category == ft.DUPLICATE_IDEMPOTENT_KEY  # type: ignore[union-attr]


def test_insufficient_balance_is_terminal_and_classified() -> None:
    harness = _Harness([_Response(200, {"retCode": 170131, "retMsg": "Insufficient balance."})])
    with pytest.raises(BybitAPIError) as caught:
        harness.client.place_spot_order(_create())
    assert caught.value.code == 170131 and caught.value.retryable is False
    assert caught.value.failure.category == ft.INSUFFICIENT_BALANCE  # type: ignore[union-attr]
    assert len(harness.sent) == 1


def test_http_403_is_not_retried_and_keeps_its_status_as_the_code() -> None:
    forbidden = urllib.error.HTTPError("https://example.invalid", 403, "Forbidden", {}, io.BytesIO(b""))
    harness = _Harness([forbidden] * 4)
    with pytest.raises(BybitAPIError) as caught:
        harness.client.request("GET", "/v5/market/tickers", {"category": "spot"})
    assert caught.value.code == 403 and len(harness.sent) == 1
    assert caught.value.failure.category == ft.AUTH_REJECTED  # type: ignore[union-attr]


def test_a_rate_limited_read_sleeps_until_the_venue_reset() -> None:
    reset_ms = int((1_700_000_000.0 + 1.5) * 1000)
    harness = _Harness(
        [
            _Response(200, {"retCode": 10006, "retMsg": "Too many visits"},
                      {"X-Bapi-Limit-Reset-Timestamp": str(reset_ms)}),
            _Response(200, OK),
        ]
    )
    assert harness.client.request("GET", "/v5/market/tickers", {"category": "spot"})["retCode"] == 0
    assert harness.sleeps[0] >= 1.5 - 1e-9
    assert len(harness.sent) == 2


def test_a_rate_limited_amend_is_resent_because_it_was_never_admitted() -> None:
    harness = _Harness([_Response(200, {"retCode": 10006, "retMsg": "Too many visits"}), _Response(200, OK)])
    harness.client.amend_spot_order({"category": "spot", "symbol": "BTCUSDT", "orderLinkId": "p3t", "qty": "1"})
    assert len(harness.sent) == 2


def test_a_retryable_read_stops_at_the_deadline() -> None:
    harness = _Harness([TimeoutError("timed out")] * 10, retries=10, timeout_sec=0.5)
    with pytest.raises((BybitDeadlineExceeded, TimeoutError)):
        harness.client.request("GET", "/v5/market/tickers", {"category": "spot"})
    assert harness.now <= 0.5 + 1e-9, "never slept past the absolute deadline"


def test_every_failure_and_every_decision_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    harness = _Harness([TimeoutError("timed out")])
    with caplog.at_level(logging.INFO, logger="po3.bybit"), pytest.raises(TimeoutError):
        harness.client.cancel_spot_order({"category": "spot", "symbol": "BTCUSDT", "orderLinkId": "p3eunit"})
    text = caplog.text
    assert "[execution_failure]" in text and "category=TRANSPORT_TIMEOUT" in text
    assert "[bybit_retry]" in text and "reason=write_without_idempotency_key" in text
    assert "unit-test-secret" not in text and "unit-test-key" not in text


def test_only_create_carries_an_idempotency_key() -> None:
    assert BybitRestClient.idempotency_key("POST", "/v5/order/create", {"orderLinkId": "x"}) == "x"
    assert BybitRestClient.idempotency_key("POST", "/v5/order/cancel", {"orderLinkId": "x"}) == ""
    assert BybitRestClient.idempotency_key("POST", "/v5/order/amend", {"orderLinkId": "x"}) == ""
    assert BybitRestClient.idempotency_key("GET", "/v5/order/create", {"orderLinkId": "x"}) == ""
