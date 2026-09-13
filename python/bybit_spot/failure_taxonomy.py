"""One closed vocabulary for "why did this Bybit call not succeed?".

Part 2 §9.  Before this module every caller invented its own wording at the
point of failure, so the same 170131 was reported as ``insufficient balance``,
``order rejected`` and ``bybit_api_error:170131`` in three places, and no
counter could be summed across them.  Worse, an unrecognised failure looked
exactly like a recognised one -- a string nobody had seen before still read as
a sentence, so a gap in this side's understanding was indistinguishable from a
venue verdict this side understood.

The taxonomy answers three questions and keeps them apart:

``category``   what happened, from a closed set of nine;
``domain``     whose problem it is, from a closed set of five -- this is what
               decides who has to act, and it is the field an operator reads
               first;
``retryable``  whether repeating the identical call could produce a different
               answer.  It is a property of the failure alone.  Whether the
               call may *actually* be repeated is a separate question that
               ``retry_policy`` answers, because it also depends on whether the
               call is safe to send twice.

Nothing here talks to Bybit, sleeps, or decides anything.  It classifies.

The unmapped case is deliberately loud.  An unknown ``retCode`` is classified
``REQUEST_CONTRACT_REJECTED`` / ``local_contract`` -- the venue evaluated the
request and this side does not know what it said, which is a gap on this side
and is never retried -- and the record carries ``mapped=False`` so the gap is
visible as a gap instead of being absorbed into a bucket that looks understood.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

FAILURE_TAXONOMY_VERSION = "20260912_bybit_spot_failure_taxonomy_v1"

# --- the five domains -------------------------------------------------------
# Who has to act.  Every category belongs to exactly one.
DOMAIN_TRANSPORT = "transport"
#: The call produced no business verdict at all: it timed out, the connection
#: failed, or the venue answered 5xx.  Nothing is known about whether the venue
#: acted on it, which is why this domain drives the idempotency question.
DOMAIN_ADMISSION = "admission"
#: The venue refused to *admit* the request.  It was definitely not acted on,
#: and waiting is the entire remedy.
DOMAIN_AUTHORIZATION = "authorization"
#: Credentials, signature, permissions, IP allow-list.  Repeating changes
#: nothing; an operator has to change something outside this process.
DOMAIN_VENUE_REJECTION = "venue_rejection"
#: The venue evaluated the request against real account or market state and
#: refused it.  The request was well-formed; the world said no.
DOMAIN_LOCAL_CONTRACT = "local_contract"
#: This side built, signed or interpreted something wrong.  The fix is in this
#: repository, and no amount of retrying will produce it.

DOMAINS: tuple[str, ...] = (
    DOMAIN_TRANSPORT,
    DOMAIN_ADMISSION,
    DOMAIN_AUTHORIZATION,
    DOMAIN_VENUE_REJECTION,
    DOMAIN_LOCAL_CONTRACT,
)

# --- the nine categories ----------------------------------------------------
TRANSPORT_TIMEOUT = "TRANSPORT_TIMEOUT"
TRANSPORT_CONNECTION = "TRANSPORT_CONNECTION"
VENUE_UNAVAILABLE = "VENUE_UNAVAILABLE"
RATE_LIMITED = "RATE_LIMITED"
AUTH_REJECTED = "AUTH_REJECTED"
INSUFFICIENT_BALANCE = "INSUFFICIENT_BALANCE"
ORDER_NOT_FOUND = "ORDER_NOT_FOUND"
DUPLICATE_IDEMPOTENT_KEY = "DUPLICATE_IDEMPOTENT_KEY"
REQUEST_CONTRACT_REJECTED = "REQUEST_CONTRACT_REJECTED"

CATEGORIES: tuple[str, ...] = (
    TRANSPORT_TIMEOUT,
    TRANSPORT_CONNECTION,
    VENUE_UNAVAILABLE,
    RATE_LIMITED,
    AUTH_REJECTED,
    INSUFFICIENT_BALANCE,
    ORDER_NOT_FOUND,
    DUPLICATE_IDEMPOTENT_KEY,
    REQUEST_CONTRACT_REJECTED,
)

CATEGORY_DOMAIN: dict[str, str] = {
    TRANSPORT_TIMEOUT: DOMAIN_TRANSPORT,
    TRANSPORT_CONNECTION: DOMAIN_TRANSPORT,
    VENUE_UNAVAILABLE: DOMAIN_TRANSPORT,
    RATE_LIMITED: DOMAIN_ADMISSION,
    AUTH_REJECTED: DOMAIN_AUTHORIZATION,
    INSUFFICIENT_BALANCE: DOMAIN_VENUE_REJECTION,
    ORDER_NOT_FOUND: DOMAIN_VENUE_REJECTION,
    DUPLICATE_IDEMPOTENT_KEY: DOMAIN_VENUE_REJECTION,
    REQUEST_CONTRACT_REJECTED: DOMAIN_LOCAL_CONTRACT,
}

#: Whether repeating the identical call could produce a different answer.
#: ``DUPLICATE_IDEMPOTENT_KEY`` is False for a reason worth stating: it is not
#: a failure to overcome but a *proof of presence* -- the order this side was
#: about to place already exists, so the correct response is to go and read it,
#: never to try again under a new identity.
CATEGORY_RETRYABLE: dict[str, bool] = {
    TRANSPORT_TIMEOUT: True,
    TRANSPORT_CONNECTION: True,
    VENUE_UNAVAILABLE: True,
    RATE_LIMITED: True,
    AUTH_REJECTED: False,
    INSUFFICIENT_BALANCE: False,
    ORDER_NOT_FOUND: False,
    DUPLICATE_IDEMPOTENT_KEY: False,
    REQUEST_CONTRACT_REJECTED: False,
}

# --- the Bybit V5 return codes this side understands -------------------------
# Codes are grouped by what they mean, not by their numeric neighbourhood.
RET_CODE_CATEGORY: dict[int, str] = {
    # Rate limiting / capacity.  10006 is the documented "too many visits";
    # 10018 is the IP-level limit.  Both are refusals to admit.
    10006: RATE_LIMITED,
    10018: RATE_LIMITED,
    # Server-side trouble with no business meaning.
    10000: VENUE_UNAVAILABLE,
    10016: VENUE_UNAVAILABLE,
    # Credentials, signature, permissions.
    10003: AUTH_REJECTED,
    10004: AUTH_REJECTED,
    10005: AUTH_REJECTED,
    10010: AUTH_REJECTED,
    33004: AUTH_REJECTED,
    # Request shape / parameters / timestamps -- this side's fault.
    10001: REQUEST_CONTRACT_REJECTED,
    10002: REQUEST_CONTRACT_REJECTED,
    170136: REQUEST_CONTRACT_REJECTED,
    170137: REQUEST_CONTRACT_REJECTED,
    170140: REQUEST_CONTRACT_REJECTED,  # order value below the minimum notional
    170003: REQUEST_CONTRACT_REJECTED,  # TP/SL order type not supported as sent
    170332: REQUEST_CONTRACT_REJECTED,  # TP must sit above the order price
    # The venue looked at real state and said no.
    170131: INSUFFICIENT_BALANCE,
    170033: INSUFFICIENT_BALANCE,
    170213: ORDER_NOT_FOUND,
    110001: ORDER_NOT_FOUND,
    # The same identity was already used.  Kept identical to the set the
    # execution layer resolves by reading the order back
    # (``SpotExecution.DUPLICATE_REQUEST_CODES``) so the two cannot disagree.
    170141: DUPLICATE_IDEMPOTENT_KEY,
    110072: DUPLICATE_IDEMPOTENT_KEY,
    10014: DUPLICATE_IDEMPOTENT_KEY,
}

#: HTTP status codes carry a verdict of their own when there is no body to read.
#: 403 is worth a sentence: Bybit answers it for an IP-level access refusal (the
#: documented rate-limit ban, which lasts minutes, or a region block) rather
#: than for a bad signature, which comes back as a ``retCode``.  Either way no
#: retry inside a request deadline can clear it and an operator has to act, so
#: it sits in the authorization domain and is never retried.
HTTP_STATUS_CATEGORY: dict[int, str] = {
    401: AUTH_REJECTED,
    403: AUTH_REJECTED,
    429: RATE_LIMITED,
}

#: Transport-level failure kinds, named by the caller rather than sniffed out
#: of an exception string.
ERROR_KIND_CATEGORY: dict[str, str] = {
    "timeout": TRANSPORT_TIMEOUT,
    "connection": TRANSPORT_CONNECTION,
}


@dataclass(frozen=True)
class FailureRecord:
    """One classified failure, ready to be logged, counted or persisted."""

    category: str
    domain: str
    retryable: bool
    #: False when nothing in this module recognised the failure.  A caller may
    #: act on the category -- it is the fail-closed one -- but must never claim
    #: the venue's meaning was understood.
    mapped: bool
    #: The raw evidence, kept verbatim so a report can quote the venue rather
    #: than paraphrase it.
    ret_code: int | None = None
    http_status: int | None = None
    error_kind: str = ""
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": FAILURE_TAXONOMY_VERSION,
            "category": self.category,
            "domain": self.domain,
            "retryable": self.retryable,
            "mapped": self.mapped,
            "ret_code": self.ret_code,
            "http_status": self.http_status,
            "error_kind": self.error_kind,
            "detail": self.detail,
        }

    def log_line(self, *, action: str, path: str = "", method: str = "") -> str:
        """The ``[execution_failure]`` line.

        One shape for every failure, so the whole class is greppable and the
        fields line up column-wise across categories.
        """

        return (
            "[execution_failure]"
            f" schema={FAILURE_TAXONOMY_VERSION}"
            f" method={method or '-'}"
            f" path={path or '-'}"
            f" category={self.category}"
            f" domain={self.domain}"
            f" retryable={'true' if self.retryable else 'false'}"
            f" mapped={'true' if self.mapped else 'false'}"
            f" ret_code={self.ret_code if self.ret_code is not None else '-'}"
            f" http_status={self.http_status if self.http_status is not None else '-'}"
            f" error_kind={self.error_kind or '-'}"
            f" action={action}"
            f" detail={self.detail or '-'}"
        )


def _record(
    category: str,
    *,
    mapped: bool,
    ret_code: int | None = None,
    http_status: int | None = None,
    error_kind: str = "",
    detail: str = "",
) -> FailureRecord:
    return FailureRecord(
        category=category,
        domain=CATEGORY_DOMAIN[category],
        retryable=CATEGORY_RETRYABLE[category],
        mapped=mapped,
        ret_code=ret_code,
        http_status=http_status,
        error_kind=error_kind,
        detail=detail,
    )


def classify(
    *,
    ret_code: int | None = None,
    http_status: int | None = None,
    error_kind: str = "",
    detail: str = "",
) -> FailureRecord:
    """Classify one failed Bybit call.

    Precedence is deliberate and is the opposite of "first field present wins".
    A Bybit body is the most specific evidence available, so ``ret_code`` is
    read first even when an HTTP status is also present -- a 200 carrying
    ``retCode=170131`` is an insufficient-balance rejection, not a success, and
    a 429 carrying ``retCode=10006`` is the same fact stated twice.
    """

    if ret_code is not None and ret_code != 0:
        category = RET_CODE_CATEGORY.get(int(ret_code))
        if category is not None:
            return _record(
                category,
                mapped=True,
                ret_code=int(ret_code),
                http_status=http_status,
                error_kind=error_kind,
                detail=detail,
            )
        # The venue answered with something this side has never mapped.  Fail
        # closed: never retried, and flagged as unmapped so the gap is visible.
        return _record(
            REQUEST_CONTRACT_REJECTED,
            mapped=False,
            ret_code=int(ret_code),
            http_status=http_status,
            error_kind=error_kind,
            detail=detail or f"unmapped_ret_code:{int(ret_code)}",
        )

    if error_kind:
        category = ERROR_KIND_CATEGORY.get(error_kind)
        if category is not None:
            return _record(
                category,
                mapped=True,
                http_status=http_status,
                error_kind=error_kind,
                detail=detail,
            )

    if http_status is not None:
        category = HTTP_STATUS_CATEGORY.get(int(http_status))
        if category is not None:
            return _record(
                category,
                mapped=True,
                http_status=int(http_status),
                error_kind=error_kind,
                detail=detail,
            )
        if int(http_status) >= 500:
            return _record(
                VENUE_UNAVAILABLE,
                mapped=True,
                http_status=int(http_status),
                error_kind=error_kind,
                detail=detail,
            )
        if 400 <= int(http_status) < 500:
            return _record(
                REQUEST_CONTRACT_REJECTED,
                mapped=True,
                http_status=int(http_status),
                error_kind=error_kind,
                detail=detail,
            )

    # Nothing identifiable at all.  This is still a failure and it is still not
    # safe to repeat blindly, so it takes the fail-closed category and says so.
    return _record(
        REQUEST_CONTRACT_REJECTED,
        mapped=False,
        ret_code=ret_code,
        http_status=http_status,
        error_kind=error_kind,
        detail=detail or "unclassified_failure",
    )


def classify_response(body: Mapping[str, Any], *, http_status: int | None = None) -> FailureRecord | None:
    """Classify a decoded Bybit body, or return ``None`` when it succeeded."""

    try:
        code = int(body.get("retCode", 0))
    except (TypeError, ValueError):
        return _record(
            REQUEST_CONTRACT_REJECTED,
            mapped=False,
            http_status=http_status,
            detail="ret_code_not_an_integer",
        )
    if code == 0:
        return None
    return classify(
        ret_code=code,
        http_status=http_status,
        detail=str(body.get("retMsg", "") or ""),
    )
