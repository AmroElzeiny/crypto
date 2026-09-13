"""Whether a failed Bybit call may be sent again, and when.

Part 2 §9.  ``failure_taxonomy`` answers "could repeating this produce a
different answer?".  That is not enough to repeat a call, because a retry is
only safe when repeating it cannot *double* anything.  This module answers the
second half:

    retry  =  the failure is retryable
              AND the call is safe to send twice
              AND the budget allows another attempt
              AND the wait plus that attempt still fit inside the deadline

The safety half is the one that matters.  A GET is safe by construction -- it
changes nothing, so a duplicate is free.  A POST is not: ``/v5/order/create``
that times out may have been admitted and may be filling right now, and a blind
resubmission is a second position.  The rule this module enforces is therefore
narrow and mechanical:

    **a write is retried only when it carries an idempotency key, or when the
    venue proved it never admitted the call.**

The second half is the admission domain: a rate-limit refusal (10006, 10018,
HTTP 429) is issued before the request is evaluated, so nothing was done and a
resubmission cannot double anything.  Every other failure of a keyless write
-- a timeout, a dropped connection, a 5xx -- is ambiguous: the venue may have
acted on it.

With an ``orderLinkId`` a resubmission is not a second order -- Bybit answers
170141 (duplicate) if the first one landed, which is the taxonomy's
``DUPLICATE_IDEMPOTENT_KEY`` and is *proof the order exists*, not a failure.
Without one, an ambiguous failure is terminal and the caller must reconcile by
reading state, never by guessing.  The reference system (``bybit_spot_python``)
reaches a similar place from the other end: it retries public reads twice and
never retries a private write, treating already-in-the-desired-state errors as
success.  This module keeps that safety and adds the case the reference gives
up: a write that *is* addressable by a key can be retried, because the venue
itself will refuse the duplicate.

Waiting is the venue's decision wherever it states one.  Bybit publishes
``X-Bapi-Limit-Reset-Timestamp`` (epoch milliseconds) on rate-limited
responses, and HTTP carries ``Retry-After`` (seconds).  Either is honoured
verbatim rather than capped, because a cap would mean resuming before the venue
said the window reopened -- which re-triggers the same limit.  The deadline,
not a cap, decides whether such a wait is affordable.  Where the venue states
nothing, the wait is exponential with jitter derived from the request identity,
so a replay sleeps identically while concurrent workers decorrelate instead of
retrying in lockstep.

Nothing here sleeps or performs I/O.  It returns a decision; the caller sleeps.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Mapping

from .failure_taxonomy import (
    DOMAIN_ADMISSION,
    DUPLICATE_IDEMPOTENT_KEY,
    RATE_LIMITED,
    FailureRecord,
)

RETRY_POLICY_VERSION = "20260912_bybit_spot_retry_policy_v1"

#: Methods that change nothing at the venue and are therefore always safe to
#: repeat.  Everything else is a write.
SAFE_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS"})

DEFAULT_MAX_ATTEMPTS = 4
DEFAULT_BACKOFF_INITIAL_SEC = 0.20
DEFAULT_BACKOFF_MAX_SEC = 8.0

RATE_LIMIT_RESET_HEADER = "X-Bapi-Limit-Reset-Timestamp"
RETRY_AFTER_HEADER = "Retry-After"

# --- the decision reasons, as a closed set ----------------------------------
REASON_RETRY_TRANSPORT = "retry_transport_failure"
REASON_RETRY_RATE_LIMIT = "retry_rate_limited"
REASON_NOT_RETRYABLE = "failure_is_not_retryable"
REASON_WRITE_WITHOUT_KEY = "write_without_idempotency_key"
REASON_BUDGET_EXHAUSTED = "retry_budget_exhausted"
REASON_DEADLINE = "deadline_leaves_no_room_for_another_attempt"
REASON_DUPLICATE_IS_PRESENCE = "duplicate_key_is_proof_of_presence_not_a_retry"


@dataclass(frozen=True)
class RetryDecision:
    retry: bool
    reason: str
    wait_sec: float
    #: Where the wait came from, so a long sleep can be attributed to the venue
    #: rather than read as this side stalling.
    wait_source: str
    attempt: int
    max_attempts: int
    category: str
    domain: str
    idempotent: bool

    def log_line(self, *, method: str, path: str) -> str:
        """The ``[bybit_retry]`` line.

        Emitted for every decision, including every refusal -- a retry that did
        not happen is the more interesting half, and a policy that only logs
        when it acts cannot be audited for what it declined.
        """

        return (
            "[bybit_retry]"
            f" schema={RETRY_POLICY_VERSION}"
            f" method={method}"
            f" path={path}"
            f" attempt={self.attempt}/{self.max_attempts}"
            f" category={self.category}"
            f" domain={self.domain}"
            f" idempotent={'true' if self.idempotent else 'false'}"
            f" retry={'true' if self.retry else 'false'}"
            f" wait_sec={self.wait_sec:.3f}"
            f" wait_source={self.wait_source}"
            f" reason={self.reason}"
        )


def is_idempotent(
    method: str,
    *,
    idempotency_key: str = "",
) -> bool:
    """Can this exact call be sent twice without doubling anything?"""

    if method.upper() in SAFE_METHODS:
        return True
    return bool(idempotency_key)


def _header(headers: Mapping[str, str] | None, name: str) -> str:
    if not headers:
        return ""
    lowered = name.lower()
    for key, value in headers.items():
        if str(key).lower() == lowered:
            return str(value)
    return ""


def venue_stated_wait_sec(
    headers: Mapping[str, str] | None,
    *,
    now_ms: float,
) -> tuple[float, str]:
    """The wait the venue itself asked for, in seconds, and where it came from.

    Returns ``(0.0, "")`` when the venue stated nothing.  A reset timestamp in
    the past yields 0.0 -- the window has already reopened, and inventing a
    wait the venue did not ask for would be this side guessing.
    """

    reset = _header(headers, RATE_LIMIT_RESET_HEADER)
    if reset:
        try:
            reset_ms = float(reset)
        except (TypeError, ValueError):
            reset_ms = 0.0
        if reset_ms > 0.0:
            return max(0.0, (reset_ms - float(now_ms)) / 1000.0), "venue_rate_limit_reset_header"

    retry_after = _header(headers, RETRY_AFTER_HEADER)
    if retry_after:
        try:
            seconds = float(retry_after)
        except (TypeError, ValueError):
            seconds = 0.0
        if seconds > 0.0:
            return seconds, "venue_retry_after_header"

    return 0.0, ""


def backoff_sec(
    attempt: int,
    *,
    identity: str = "",
    initial: float = DEFAULT_BACKOFF_INITIAL_SEC,
    maximum: float = DEFAULT_BACKOFF_MAX_SEC,
) -> float:
    """Exponential backoff with identity-derived jitter.

    The jitter is a deterministic function of ``identity`` and the attempt, not
    of a random source, so replaying the same request sleeps the same way while
    two different requests still decorrelate.  A random jitter would make a
    failing sequence unreproducible for exactly the runs that need reproducing.
    """

    base = min(float(maximum), float(initial) * (2 ** max(0, int(attempt))))
    if not identity:
        return base
    digest = hashlib.sha256(f"{identity}|{attempt}".encode("utf-8")).digest()
    fraction = int.from_bytes(digest[:4], "big") / float(1 << 32)
    # Up to +25%: enough to break lockstep, never enough to change the shape of
    # the backoff curve.
    return base * (1.0 + 0.25 * fraction)


def decide(
    failure: FailureRecord,
    *,
    method: str,
    attempt: int,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    idempotency_key: str = "",
    headers: Mapping[str, str] | None = None,
    now_ms: float = 0.0,
    remaining_sec: float | None = None,
    min_attempt_cost_sec: float = 0.0,
    identity: str = "",
) -> RetryDecision:
    """Decide whether to repeat one failed call.

    ``attempt`` is zero-based: the call that just failed was attempt
    ``attempt``, and a retry would be attempt ``attempt + 1``.
    """

    method = method.upper()
    idempotent = is_idempotent(method, idempotency_key=idempotency_key)

    def refuse(reason: str) -> RetryDecision:
        return RetryDecision(
            retry=False,
            reason=reason,
            wait_sec=0.0,
            wait_source="",
            attempt=attempt,
            max_attempts=max_attempts,
            category=failure.category,
            domain=failure.domain,
            idempotent=idempotent,
        )

    # A duplicate-key answer is stated separately from the generic
    # not-retryable case, because the two mean opposite things to the caller:
    # this one says the write succeeded and must now be read back.
    if failure.category == DUPLICATE_IDEMPOTENT_KEY:
        return refuse(REASON_DUPLICATE_IS_PRESENCE)

    if not failure.retryable:
        return refuse(REASON_NOT_RETRYABLE)

    # The safety gate.  It is checked before the budget and before the deadline
    # so that an unsafe resubmission can never be reached by widening either.
    # The one exemption is a refusal to admit: the venue did nothing, so there
    # is nothing a second send could double.
    if not idempotent and failure.domain != DOMAIN_ADMISSION:
        return refuse(REASON_WRITE_WITHOUT_KEY)

    if attempt + 1 >= max_attempts:
        return refuse(REASON_BUDGET_EXHAUSTED)

    stated, source = venue_stated_wait_sec(headers, now_ms=now_ms)
    computed = backoff_sec(attempt, identity=identity)
    if stated > 0.0:
        # The venue's own number wins whenever it is the longer one.  Resuming
        # before the stated reset only earns the same refusal again.
        wait = max(stated, computed) if failure.category == RATE_LIMITED else stated
        wait_source = source if wait == stated else "exponential_backoff"
    else:
        wait = computed
        wait_source = "exponential_backoff"

    if remaining_sec is not None and wait + max(0.0, min_attempt_cost_sec) > remaining_sec:
        # Sleeping past the deadline and then failing is strictly worse than
        # failing now: it burns the caller's remaining budget for nothing.
        return refuse(REASON_DEADLINE)

    reason = REASON_RETRY_RATE_LIMIT if failure.category == RATE_LIMITED else REASON_RETRY_TRANSPORT
    return RetryDecision(
        retry=True,
        reason=reason,
        wait_sec=wait,
        wait_source=wait_source,
        attempt=attempt,
        max_attempts=max_attempts,
        category=failure.category,
        domain=failure.domain,
        idempotent=idempotent,
    )
