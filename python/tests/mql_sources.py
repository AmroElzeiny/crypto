"""The one resolver for every MQL source a test in this repository reads.

This repository (the crypto fork) and the sibling MT5 fork compile into the
same FxPro terminal.  The terminal's ``MQL5/Include/MT5_PO3_Codex`` and
``MQL5/Experts/MT5_PO3_Codex`` trees are the MT5 fork's deployed build, so a
test that reads them asserts against another repository's code -- which is how
``test_mql_accepts_every_python_trading_provider_mode`` came to fail on a
provider mode this repository never declared.

Every test reads the repository copy.  ``PO3_MQL_INCLUDE_ROOT`` and
``PO3_MQL_EXPERT_ROOT`` may point at another tree (a scratch copy used to
falsify a test against a reverted source), but never back into a terminal's
foreign ``MT5_PO3_Codex`` namespace.
"""

from __future__ import annotations

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
REPO_MQL_INCLUDE = REPO_ROOT / "CRYPTO_PO3_Codex Include"
REPO_MQL_EXPERTS = REPO_ROOT / "CRYPTO_PO3_Codex Experts"

# The terminal namespace owned by the sibling MT5 fork.  This fork deploys under
# CRYPTO_MQL_NAMESPACE instead (see the EA's #include lines).
FOREIGN_MQL_NAMESPACE = "MT5_PO3_Codex"
CRYPTO_MQL_NAMESPACE = "CRYPTO_PO3_Codex"


class ForeignMqlTreeError(RuntimeError):
    """An MQL source override pointed at the sibling fork's terminal tree."""


def is_foreign_terminal_tree(path: Path) -> bool:
    """True for ``...\\MetaQuotes\\Terminal\\<id>\\MQL5\\(Include|Experts)\\MT5_PO3_Codex``."""

    parts = [part.lower() for part in Path(path).expanduser().resolve().parts]
    if "metaquotes" not in parts or "terminal" not in parts:
        return False
    namespace = FOREIGN_MQL_NAMESPACE.lower()
    for index in range(len(parts) - 2):
        if (
            parts[index] == "mql5"
            and parts[index + 1] in ("include", "experts")
            and parts[index + 2] == namespace
        ):
            return True
    return False


def _resolve(env_name: str, default: Path, marker: str) -> Path:
    override = os.environ.get(env_name, "").strip()
    if not override:
        return default
    path = Path(override).expanduser().resolve()
    if is_foreign_terminal_tree(path):
        raise ForeignMqlTreeError(
            f"{env_name} points at the sibling MT5 fork's terminal tree ({path}); "
            "tests in this repository assert against this repository's MQL sources only"
        )
    if not (path / marker).is_file():
        raise FileNotFoundError(f"{env_name} is invalid (no {marker}): {path}")
    return path


def mql_include_root() -> Path:
    return _resolve("PO3_MQL_INCLUDE_ROOT", REPO_MQL_INCLUDE, "TradeEngine.mqh")


def mql_expert_root() -> Path:
    return _resolve("PO3_MQL_EXPERT_ROOT", REPO_MQL_EXPERTS, "PO3_AIGate_ScannerEA.mq5")
