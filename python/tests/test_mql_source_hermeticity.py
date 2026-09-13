"""Tests in this repository read this repository's MQL -- never the sibling fork's.

Root cause pinned here: this crypto fork and the MT5 fork both compile into the
same FxPro terminal, whose ``Include\\MT5_PO3_Codex`` tree is the MT5 fork's
live build.  Tests that resolved (or hardcoded) that tree asserted against the
other repository, which is why a provider mode declared only by the MT5 fork
turned ``test_mql_accepts_every_python_trading_provider_mode`` red here.
"""

from __future__ import annotations

import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ai_gate
from mql_sources import (
    CRYPTO_MQL_NAMESPACE,
    FOREIGN_MQL_NAMESPACE,
    REPO_MQL_EXPERTS,
    REPO_MQL_INCLUDE,
    ForeignMqlTreeError,
    is_foreign_terminal_tree,
    mql_expert_root,
    mql_include_root,
)
from tools import mql_source_manifest

TESTS_DIR = Path(__file__).resolve().parent
# The resolver defines the namespace it refuses; it is the one sanctioned mention.
_EXEMPT = {Path(__file__).name, "mql_sources.py"}

_NS = FOREIGN_MQL_NAMESPACE
_TERMINAL_TREE = re.compile(
    r"MQL5[\\/]+(?:Include|Experts)[\\/]+" + _NS + r"(?![\w ])", re.IGNORECASE
)
_QUOTED_NAMESPACE = re.compile(r"[\"']" + _NS + r"[\"']")


def foreign_tree_references(text: str) -> list[str]:
    """Every way a test has reached the sibling fork's terminal tree so far."""

    found = [match.group(0) for match in _TERMINAL_TREE.finditer(text)]
    if "MetaQuotes" in text or "APPDATA" in text:
        found += [match.group(0) for match in _QUOTED_NAMESPACE.finditer(text)]
    return found


def _without_overrides() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if key not in {"PO3_MQL_INCLUDE_ROOT", "PO3_MQL_EXPERT_ROOT", "MT5_INCLUDE_DIR"}
    }


class ResolverTests(unittest.TestCase):
    def test_default_roots_are_this_repository(self) -> None:
        with patch.dict(os.environ, _without_overrides(), clear=True):
            self.assertEqual(mql_include_root(), REPO_MQL_INCLUDE)
            self.assertEqual(mql_expert_root(), REPO_MQL_EXPERTS)
        self.assertTrue((REPO_MQL_INCLUDE / "TradeEngine.mqh").is_file())
        self.assertTrue((REPO_MQL_INCLUDE / "BybitBridge.mqh").is_file())
        self.assertTrue((REPO_MQL_EXPERTS / "PO3_AIGate_ScannerEA.mq5").is_file())

    def test_override_into_the_sibling_forks_terminal_tree_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            foreign = Path(raw) / "MetaQuotes" / "Terminal" / "ABCDEF" / "MQL5" / "Include" / _NS
            foreign.mkdir(parents=True)
            (foreign / "TradeEngine.mqh").write_text("// foreign\n", encoding="utf-8")
            self.assertTrue(is_foreign_terminal_tree(foreign))
            env = _without_overrides() | {"PO3_MQL_INCLUDE_ROOT": str(foreign)}
            with patch.dict(os.environ, env, clear=True):
                with self.assertRaises(ForeignMqlTreeError):
                    mql_include_root()

    def test_override_to_a_scratch_copy_is_still_supported(self) -> None:
        # Falsification runs point the resolver at a reverted scratch tree.
        with tempfile.TemporaryDirectory() as raw:
            scratch = Path(raw) / "reverted_include"
            scratch.mkdir()
            (scratch / "TradeEngine.mqh").write_text("// reverted\n", encoding="utf-8")
            env = _without_overrides() | {"PO3_MQL_INCLUDE_ROOT": str(scratch)}
            with patch.dict(os.environ, env, clear=True):
                self.assertEqual(mql_include_root(), scratch.resolve())


class TestTreeHermeticityTests(unittest.TestCase):
    def test_detector_catches_every_form_the_foreign_tree_was_reached_by(self) -> None:
        hardcoded = "C:\\Users\\x\\AppData\\Roaming\\MetaQuotes\\Terminal\\ID\\MQL5\\Include\\" + _NS
        globbed = 'sorted(terminal_root.glob("*/MQL5/Include/' + _NS + '"))'
        joined = 'Path(os.environ["APPDATA"]) / "MetaQuotes" / "MQL5" / "Include" / "' + _NS + '"'
        for snippet in (hardcoded, globbed, joined):
            with self.subTest(snippet=snippet):
                self.assertTrue(foreign_tree_references(snippet))
        # This repository's own directory names are not the terminal namespace.
        repo_form = 'ROOT / "' + _NS + ' Include" / "Config.mqh"  # MetaQuotes'
        self.assertEqual(foreign_tree_references(repo_form), [])

    def test_no_test_reads_the_sibling_forks_terminal_tree(self) -> None:
        offenders: dict[str, list[str]] = {}
        for path in sorted(TESTS_DIR.glob("*.py")):
            if path.name in _EXEMPT:
                continue
            hits = foreign_tree_references(path.read_text(encoding="utf-8", errors="replace"))
            if hits:
                offenders[path.name] = hits
        self.assertEqual(offenders, {}, "resolve MQL through tests/mql_sources.py")


class ForkNamespaceTests(unittest.TestCase):
    def test_every_expert_includes_this_forks_namespace(self) -> None:
        include_lines: dict[str, list[str]] = {}
        for path in sorted(REPO_MQL_EXPERTS.glob("*.mq5")):
            lines = [
                line.strip()
                for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
                if line.strip().startswith("#include")
            ]
            include_lines[path.name] = lines
            for line in lines:
                with self.subTest(expert=path.name, line=line):
                    self.assertNotIn(_NS, line)
        scanner = include_lines["PO3_AIGate_ScannerEA.mq5"]
        for header in ("Config.mqh", "MarketWatchScanner.mqh", "TradeEngine.mqh"):
            self.assertIn(f'#include "../../Include/{CRYPTO_MQL_NAMESPACE}/{header}"', scanner)
        self.assertIn(
            f"#include <{CRYPTO_MQL_NAMESPACE}\\JsonLite.mqh>",
            include_lines["PO3_JsonIndexSelfTest.mq5"],
        )

    def test_runtime_deployment_manifest_hashes_this_forks_namespace(self) -> None:
        self.assertEqual(ai_gate.MQL_TERMINAL_NAMESPACE, CRYPTO_MQL_NAMESPACE)
        with patch.dict(os.environ, _without_overrides(), clear=True):
            self.assertEqual(ai_gate._default_mql_deployed_include_dir().name, CRYPTO_MQL_NAMESPACE)
        with tempfile.TemporaryDirectory() as raw:
            env = _without_overrides() | {"APPDATA": raw}
            with patch.dict(os.environ, env, clear=True):
                trees = mql_source_manifest.terminal_trees()
        self.assertEqual({path.name for path in trees.values()}, {CRYPTO_MQL_NAMESPACE})


if __name__ == "__main__":
    unittest.main()
