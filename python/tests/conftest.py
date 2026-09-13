"""Test isolation from the live MT5/AI runtime artifacts."""

import pytest


@pytest.fixture(autouse=True)
def disable_live_ai_usage_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    """A unit test must never append synthetic calls to production usage logs."""

    monkeypatch.setenv("AI_USAGE_LOG_ENABLE", "false")


@pytest.fixture(autouse=True)
def isolate_tests_from_private_dotenv(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """A unit test must never load the operator's private .env or resolve the
    deployed bus/state DB.

    BybitConfig.from_env() with no arguments reads python/.env through
    bybit_spot.config.load_dotenv; that file resolves the deployed PO3_AI_BUS
    and bybit_spot.sqlite3, so a test that called it could touch live state.
    No test needs the private environment.

    R5 (run 20260912T233722Z-ca076524): with load_dotenv neutralized, a bare
    from_env() STILL resolved the deployed paths -- COMMON_FILES_DIR falls back
    to %APPDATA%\\MetaQuotes\\Terminal\\Common\\Files and BYBIT_STATE_DB then
    derives <bus>\\bybit\\state\\bybit_spot.sqlite3.  Acknowledgement rows were
    lost from the deployed DB while test-adjacent probes ran, so the two
    path-resolving variables are pinned to a throwaway directory for every
    test: even a bare BybitConfig.from_env() can no longer name the live bus
    or state DB, let alone open it.
    """
    import bybit_spot.config as bybit_config
    monkeypatch.setattr(bybit_config, "load_dotenv", lambda *args, **kwargs: None)
    isolated = tmp_path_factory.mktemp("bybit-isolation")
    monkeypatch.setenv("COMMON_FILES_DIR", str(isolated))
    monkeypatch.setenv(
        "BYBIT_STATE_DB", str(isolated / "bybit" / "state" / "bybit_spot.sqlite3")
    )


@pytest.fixture(autouse=True)
def refuse_non_temp_state_databases(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test may never open a state DB outside the throwaway temp tree.

    The deployed bybit_spot.sqlite3 lives under %APPDATA%\\MetaQuotes; a test
    (or a future copy/paste) that resolved that path could read or DELETE
    acknowledgement rows.  Every legitimate test builds its store under
    tmp_path, so anything outside the system temp root is refused.
    """
    import tempfile
    from pathlib import Path

    import bybit_spot.state as state_module

    temp_root = Path(tempfile.gettempdir()).resolve()
    original = state_module.BybitStateStore.__init__

    def guarded(self, path, *args, **kwargs):  # type: ignore[no-untyped-def]
        resolved = Path(path).resolve()
        if resolved != temp_root and temp_root not in resolved.parents:
            raise AssertionError(f"test_opened_non_temp_state_db:{resolved}")
        return original(self, path, *args, **kwargs)

    monkeypatch.setattr(state_module.BybitStateStore, "__init__", guarded)
