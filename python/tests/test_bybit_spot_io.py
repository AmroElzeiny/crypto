"""Windows-safe bounded retry at the atomic-publish ``os.replace`` boundary.

The Bybit service publishes ``bybit/active_universe.json`` through the
shared MetaQuotes Common Files bus. On Windows the MT5-side reader (or a
scanner) can momentarily hold the target open, so ``os.replace`` fails
with a transient sharing violation / access denial even though the
payload is already flushed and durable in the temp file. These tests pin
that:

* only transient share/access races are retried, inside the declared
  attempt budget, reusing the already-written temp file;
* budget exhaustion re-raises the real underlying ``OSError`` and leaves
  the previous complete artifact untouched;
* non-transient I/O errors fail closed on the first attempt;
* the temp file is always cleaned up, and the happy path / deterministic
  JSON round-trip are unchanged.

All delays and replacements are mocked; no test sleeps for real.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from bybit_spot.correlation import CORRELATION_SCHEMA_VERSION
from bybit_spot.io import (
    ATOMIC_WRITE_REPLACE_ATTEMPTS,
    ATOMIC_WRITE_REPLACE_DELAY_SEC,
    atomic_write_bytes,
    atomic_write_json,
    read_json,
)
from bybit_spot.service import BybitSpotService

MANIFEST = {
    "schema_version": "bybit.active_universe.v1",
    "venue": "bybit_spot",
    "symbols": [{"symbol": "BTCUSDT", "status": "TRADING"}],
}
PAYLOAD = json.dumps(
    MANIFEST,
    ensure_ascii=False,
    sort_keys=True,
    separators=(",", ":"),
    allow_nan=False,
).encode("utf-8")


def _patch_replace(side_effect: Any):
    return patch("bybit_spot.io.os.replace", side_effect=side_effect)


# --------------------------------------------------------------------------
# transient failures that recover inside the budget
# --------------------------------------------------------------------------


def test_transient_sharing_violation_recovers_within_budget(tmp_path: Path) -> None:
    target = tmp_path / "active_universe.json"
    real_replace = os.replace
    replace_calls = 0

    def sharing_violation_then_replace(src: Path, dst: Path) -> None:
        nonlocal replace_calls
        replace_calls += 1
        if replace_calls < 3:
            raise PermissionError(13, "sharing violation", str(src))
        real_replace(src, dst)

    with _patch_replace(sharing_violation_then_replace), \
            patch("bybit_spot.io.time.sleep") as sleep:
        atomic_write_bytes(target, PAYLOAD)

    assert replace_calls == 3
    assert target.read_bytes() == PAYLOAD
    assert read_json(target) == MANIFEST
    delays = [call.args[0] for call in sleep.call_args_list]
    assert delays == [pytest.approx(ATOMIC_WRITE_REPLACE_DELAY_SEC * step) for step in (1, 2)]
    assert all(delay > 0 for delay in delays)
    assert [entry.name for entry in tmp_path.iterdir()] == ["active_universe.json"]


def test_transient_winerror_5_access_denied_recovers_within_budget(tmp_path: Path) -> None:
    target = tmp_path / "active_universe.json"
    real_replace = os.replace
    replace_calls = 0

    def access_denied_then_replace(src: Path, dst: Path) -> None:
        nonlocal replace_calls
        replace_calls += 1
        if replace_calls < 2:
            # WinError 5 surfaces from os.replace with errno EACCES bound to it.
            raise PermissionError(13, "Access is denied", str(src), 5)
        real_replace(src, dst)

    with _patch_replace(access_denied_then_replace), \
            patch("bybit_spot.io.time.sleep") as sleep:
        atomic_write_bytes(target, PAYLOAD)

    assert replace_calls == 2
    assert target.read_bytes() == PAYLOAD
    assert read_json(target) == MANIFEST
    delays = [call.args[0] for call in sleep.call_args_list]
    assert delays == [pytest.approx(ATOMIC_WRITE_REPLACE_DELAY_SEC)]
    assert [entry.name for entry in tmp_path.iterdir()] == ["active_universe.json"]


# --------------------------------------------------------------------------
# permanent / non-retryable failures
# --------------------------------------------------------------------------


def test_permanent_sharing_violation_exhausts_budget_and_preserves_prior_artifact(
    tmp_path: Path,
) -> None:
    target = tmp_path / "active_universe.json"
    previous = b'{"schema_version":"bybit.active_universe.v1","stale":true}'
    target.write_bytes(previous)
    replace_calls = 0

    def always_denied(src: Path, _dst: Path) -> None:
        nonlocal replace_calls
        replace_calls += 1
        raise PermissionError(13, "sharing violation", str(src), 32)

    with _patch_replace(always_denied), \
            patch("bybit_spot.io.time.sleep") as sleep:
        with pytest.raises(PermissionError) as excinfo:
            atomic_write_bytes(target, PAYLOAD)

    assert replace_calls == ATOMIC_WRITE_REPLACE_ATTEMPTS
    assert sleep.call_count == ATOMIC_WRITE_REPLACE_ATTEMPTS - 1
    assert all(call.args[0] > 0 for call in sleep.call_args_list)
    # The real underlying error reaches the caller with its codes intact.
    assert excinfo.value.errno == 13
    assert excinfo.value.winerror == 32
    # Target still holds the previous complete artifact, never the partial attempt.
    assert target.read_bytes() == previous
    # The temp file was cleaned despite the failure.
    assert [entry.name for entry in tmp_path.iterdir()] == ["active_universe.json"]


def test_non_transient_error_is_not_retried(tmp_path: Path) -> None:
    target = tmp_path / "active_universe.json"
    replace_calls = 0

    def missing_source(src: Path, _dst: Path) -> None:
        nonlocal replace_calls
        replace_calls += 1
        raise FileNotFoundError(2, "no such file or directory", str(src))

    with _patch_replace(missing_source), \
            patch("bybit_spot.io.time.sleep") as sleep:
        with pytest.raises(FileNotFoundError):
            atomic_write_bytes(target, PAYLOAD)

    assert replace_calls == 1
    assert sleep.call_count == 0
    assert not target.exists()
    assert [entry.name for entry in tmp_path.iterdir()] == []


# --------------------------------------------------------------------------
# unchanged durable-publish behavior
# --------------------------------------------------------------------------


def test_atomic_write_json_round_trip_is_deterministic(tmp_path: Path) -> None:
    target = tmp_path / "active_universe.json"
    payload = {
        "schema_version": "bybit.active_universe.v1",
        "venue": "bybit_spot",
        "nested": {"zebra": 1, "alpha": {"two": 2, "one": [1, 2]}},
        "symbols": [{"symbol": "BTCUSDT"}, {"symbol": "ETHUSDT"}],
    }
    atomic_write_json(target, payload)
    first = target.read_bytes()
    atomic_write_json(target, payload)

    expected = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    assert first == expected
    assert target.read_bytes() == first
    assert read_json(target) == payload


def test_happy_path_publish_leaves_only_the_target(tmp_path: Path) -> None:
    target = tmp_path / "active_universe.json"
    atomic_write_bytes(target, PAYLOAD)

    assert target.read_bytes() == PAYLOAD
    assert [entry.name for entry in tmp_path.iterdir()] == ["active_universe.json"]


# --------------------------------------------------------------------------
# R7 (run 20260912T233722Z-ca076524): reproduction of the manifest shadowing
# that faulted the EA scan.  The serialization itself is DELIBERATELY kept
# (sort_keys=True gives the manifest byte-stable republishes); the fix lives
# on the reading side (MQL Strict/top-level-only readers).  This test pins the
# producer fact the reader contract must survive: with a nested "correlation"
# object carrying the same key names, the NESTED occurrences are serialized
# before the top-level ones, so a first-match-at-any-depth reader reads the
# correlation block's values as if they were the document's.
# --------------------------------------------------------------------------


def _manifest_like_payload() -> dict[str, Any]:
    """The real active_universe.json shape: top-level schema_version, venue,
    category, generated_at_ms and symbols, plus a nested correlation block
    carrying its OWN generated_at_ms, schema_version, symbols, fault and
    pairs."""

    return {
        "schema_version": BybitSpotService.UNIVERSE_SCHEMA,
        "venue": "BYBIT",
        "category": "spot",
        "service_instance_id": "instance-under-test",
        "generation": 7,
        "generated_at_ms": 1_786_000_000_000,
        "symbols": [
            {"mt5_symbol": "BYBIT_BTCUSDT", "bybit_symbol": "BTCUSDT", "tick_size": "0.1"},
            {"mt5_symbol": "BYBIT_ETHUSDT", "bybit_symbol": "ETHUSDT", "tick_size": "0.01"},
        ],
        "correlation": {
            "schema_version": CORRELATION_SCHEMA_VERSION,
            "generated_at_ms": 1_785_999_999_000,
            "symbols": ["BTCUSDT", "ETHUSDT"],
            "fault": "",
            "pairs": [
                {"a": "BTCUSDT", "b": "ETHUSDT", "correlation": "0.81", "state": "OK", "samples": 168},
            ],
        },
    }


def _object_span(text: str, key: str) -> tuple[int, int]:
    """(start, end) of the FIRST ``"key":{...}`` object, brace-matched.

    Valid for this payload only because no string value contains a brace.
    """

    marker = f'"{key}":{{'
    start = text.index(marker)
    depth = 0
    for index in range(start + len(marker) - 1, len(text)):
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
            if depth == 0:
                return start, index
    raise AssertionError(f"unbalanced object for key {key!r}")


def test_sort_keys_writes_nested_duplicate_keys_before_the_top_level_ones(
    tmp_path: Path,
) -> None:
    target = tmp_path / "active_universe.json"
    payload = _manifest_like_payload()
    atomic_write_json(target, payload)
    text = target.read_text(encoding="utf-8")

    # The artifact still round-trips to exactly the payload.
    assert read_json(target) == payload

    corr_start, corr_end = _object_span(text, "correlation")
    for key in ("generated_at_ms", "schema_version", "symbols"):
        positions = [match.start() for match in re.finditer(f'"{key}"', text)]
        assert len(positions) == 2, (key, positions)
        nested, top_level = positions
        assert corr_start < nested < corr_end, (
            f"{key}: the FIRST serialized occurrence must be the correlation "
            "block's own key -- that is what a first-match reader resolves"
        )
        assert top_level > corr_end, f"{key}: the top-level occurrence must come last"

    # The shadowing stated the way BybitBridge's non-strict readers used to
    # see it: the first "schema_version" value on the bytes is the correlation
    # matrix's, not the manifest's, and the first "symbols" array is the
    # correlation's array of STRINGS, not the manifest's array of row objects.
    first_schema_value = re.search(r'"schema_version":"([^"]+)"', text)
    assert first_schema_value is not None
    assert first_schema_value.group(1) == CORRELATION_SCHEMA_VERSION
    first_symbols = text.index('"symbols":[')
    assert first_symbols < corr_end
    assert text[first_symbols + len('"symbols":[')] == '"', (
        "the first symbols array must be the correlation block's string array"
    )
    manifest_schema_at = text.index(f'"schema_version":"{BybitSpotService.UNIVERSE_SCHEMA}"')
    assert manifest_schema_at > corr_end


