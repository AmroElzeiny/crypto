import ctypes
import json
import math
import subprocess
import sys
import time
from pathlib import Path

from bybit_spot.io import atomic_write_json

root = Path(__file__).resolve().parent
pid = int(sys.argv[1])
kernel = ctypes.WinDLL("kernel32", use_last_error=True)
kernel.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
kernel.OpenProcess.restype = ctypes.c_void_p
kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
kernel.WaitForSingleObject.restype = ctypes.c_ulong
kernel.CloseHandle.argtypes = [ctypes.c_void_p]
handle = kernel.OpenProcess(0x00100000, False, pid)
if handle:
    kernel.WaitForSingleObject(handle, 0xFFFFFFFF)
    kernel.CloseHandle(handle)

progress = root / "resume_status.json"
universe = json.loads((root.parent / "year_dec_2025_2026/history/history.json").read_text())["symbols"]
results = json.loads(progress.read_text()) if progress.exists() else {}
if len(results) != len(universe) or any(row["status"] == "retry_required" for row in results.values()):
    print("Retry pass after cooldown for unfinished downloads", flush=True)
    time.sleep(120)
    subprocess.run([sys.executable, "-u", str(root / "resume_download.py")], check=False)
    results = json.loads(progress.read_text()) if progress.exists() else {}

tested = [row for row in results.values() if "metrics" in row]
by_status = {
    state: sum(row["status"] == state for row in results.values())
    for state in ("ready", "partial", "unavailable", "retry_required")
}
totals = {
    field: math.fsum(row["metrics"][field] for row in tested)
    for field in ("net", "long_net", "short_net")
}
totals.update({
    field: sum(row["metrics"][field] for row in tested)
    for field in ("trades", "long_trades", "short_trades")
})
atomic_write_json(root / "summary.json", {
    "period": "M15", "directions": "both", "sweep_rvol": 1.0, "reaction_rvol": 1.3,
    "displacement_rvol": 1.5, "start_utc": "2026-01-01", "end_exclusive_utc": "2026-12-10",
    "commission_bps": 0, "slippage_bps": 0, "requested": len(universe), "tested": len(tested),
    "coverage": by_status, "pending": sorted(set(universe) - results.keys()),
    "totals_for_tested_symbols": totals, "by_symbol": results,
})
print("Summary written", by_status, flush=True)
