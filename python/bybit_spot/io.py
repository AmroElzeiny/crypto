from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping

ATOMIC_WRITE_REPLACE_ATTEMPTS = 6
ATOMIC_WRITE_REPLACE_DELAY_SEC = 0.05


def _is_transient_replace_error(exc: OSError) -> bool:
    """True only for share/access races that clear without rewriting the payload.

    On Windows a still-open reader handle on the destination (the MT5-side
    reader or an antivirus/indexer scan) surfaces from ``os.replace`` as
    ``WinError 5`` (access denied), ``WinError 32``/``33`` (sharing /
    byte-range lock violation), typically with ``errno`` 13 (EACCES);
    ``errno`` 16 (EBUSY) is the POSIX sibling of the same transient race.
    Every other ``OSError`` (missing source, invalid path, full disk,
    cross-device move, ...) is permanent for this call site and must fail
    closed on the first attempt.
    """

    return (
        getattr(exc, "winerror", None) in {5, 32, 33}
        or getattr(exc, "errno", None) in {13, 16}
    )


def atomic_write_bytes(path: Path, payload: bytes) -> None:
    """Durably replace *path* without exposing a partially written artifact.

    Atomicity is preserved under retry: readers of *path* always observe
    either the previous complete artifact or the new one, never a partial
    write. Only the final ``os.replace`` boundary is retried, reusing the
    temp file that was already flushed and ``fsync``-ed; the payload is
    never rewritten between attempts. On budget exhaustion the original
    ``OSError`` is re-raised so callers see the real underlying failure,
    and the temp file is still removed by the ``finally`` block.
    """

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_temp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp = Path(raw_temp)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(1, ATOMIC_WRITE_REPLACE_ATTEMPTS + 1):
            try:
                os.replace(temp, path)
                return
            except OSError as exc:
                if not _is_transient_replace_error(exc):
                    raise
                if attempt >= ATOMIC_WRITE_REPLACE_ATTEMPTS:
                    raise
                time.sleep(ATOMIC_WRITE_REPLACE_DELAY_SEC * attempt)
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    atomic_write_bytes(path, encoded)


def read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"json_root_not_object:{path.name}")
    return value
