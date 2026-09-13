"""Every third-party runtime import is declared, and the service checks it at start.

Pins the Part 1 finding that ``websocket-client`` was declared only in
``bybit_spot/requirements.txt``, which nothing installed, so the Bybit service
started and then died inside its private-stream thread.
"""

from __future__ import annotations

import ast
import re
import sys
import unittest
from pathlib import Path

from bybit_spot import service

PYTHON_ROOT = Path(__file__).resolve().parents[1]
REQUIREMENTS = PYTHON_ROOT / "requirements.txt"
DEV_REQUIREMENTS = PYTHON_ROOT / "requirements-dev.txt"

# Import name -> distribution name, for every third-party module the runtime uses.
DISTRIBUTION_FOR_MODULE = {
    "websocket": "websocket-client",
    "openai": "openai",
    "pydantic": "pydantic",
}


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def declared_distributions(path: Path, seen: set[Path] | None = None) -> set[str]:
    seen = set() if seen is None else seen
    path = path.resolve()
    if path in seen:
        return set()
    seen.add(path)
    names: set[str] = set()
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("-r "):
            names |= declared_distributions(path.parent / line[3:].strip(), seen)
            continue
        match = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", line)
        if match:
            names.add(_normalize(match.group(0)))
    return names


def _local_modules() -> set[str]:
    local = {path.stem for path in PYTHON_ROOT.glob("*.py")}
    local |= {path.name for path in PYTHON_ROOT.iterdir() if path.is_dir()}
    return local


def third_party_imports(files: list[Path]) -> dict[str, set[str]]:
    stdlib = set(sys.stdlib_module_names)
    local = _local_modules()
    found: dict[str, set[str]] = {}
    for path in files:
        # utf-8-sig: ai_gate.py carries a byte-order mark.
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            else:
                continue
            for name in names:
                top = name.split(".", 1)[0]
                if top in stdlib or top in local or top == "__future__":
                    continue
                found.setdefault(top, set()).add(path.relative_to(PYTHON_ROOT).as_posix())
    return found


def _runtime_files() -> list[Path]:
    return sorted(PYTHON_ROOT.glob("*.py")) + sorted((PYTHON_ROOT / "bybit_spot").glob("*.py"))


class DependencyDeclarationTests(unittest.TestCase):
    def test_top_level_requirements_include_the_bybit_service_requirements(self) -> None:
        lines = [line.strip() for line in REQUIREMENTS.read_text(encoding="utf-8").splitlines()]
        self.assertIn("-r bybit_spot/requirements.txt", lines)
        self.assertIn("websocket-client", declared_distributions(REQUIREMENTS))

    def test_every_third_party_runtime_import_is_declared(self) -> None:
        declared = declared_distributions(REQUIREMENTS)
        imports = third_party_imports(_runtime_files())
        unknown = {module: files for module, files in imports.items() if module not in DISTRIBUTION_FOR_MODULE}
        self.assertEqual(unknown, {}, "map each new third-party import to its distribution")
        undeclared = {
            module: sorted(files)
            for module, files in imports.items()
            if _normalize(DISTRIBUTION_FOR_MODULE[module]) not in declared
        }
        self.assertEqual(undeclared, {}, f"declare these in {REQUIREMENTS}")

    def test_the_service_preflight_covers_every_bybit_spot_third_party_import(self) -> None:
        bybit_imports = set(third_party_imports(sorted((PYTHON_ROOT / "bybit_spot").glob("*.py"))))
        preflight = {module for module, _dist in service.RUNTIME_DEPENDENCIES}
        self.assertEqual(bybit_imports, preflight)
        for module, dist in service.RUNTIME_DEPENDENCIES:
            self.assertEqual(DISTRIBUTION_FOR_MODULE[module], dist)

    def test_dev_requirements_declare_the_test_runner(self) -> None:
        self.assertIn("pytest", declared_distributions(DEV_REQUIREMENTS))
        self.assertTrue(declared_distributions(REQUIREMENTS) <= declared_distributions(DEV_REQUIREMENTS))

    def test_preflight_fails_with_an_actionable_message(self) -> None:
        with self.assertRaises(service.MissingRuntimeDependency) as caught:
            service.check_runtime_dependencies(find_spec=lambda _name: None)
        message = str(caught.exception)
        self.assertIn("websocket-client", message)
        self.assertIn(str(service.REQUIREMENTS_FILE), message)
        self.assertIn("-m pip install -r", message)

    def test_preflight_passes_in_the_authoritative_interpreter(self) -> None:
        service.check_runtime_dependencies()


if __name__ == "__main__":
    unittest.main()
