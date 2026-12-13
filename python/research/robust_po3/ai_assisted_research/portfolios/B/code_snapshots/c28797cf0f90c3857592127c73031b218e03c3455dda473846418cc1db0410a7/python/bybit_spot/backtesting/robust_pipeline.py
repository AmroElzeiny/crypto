"""Resume sequential public-data collection, then execute the offline research plan."""

from __future__ import annotations

import argparse
import json
import time
import traceback
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from ..io import atomic_write_json
from .robust_config import ResearchConfig, code_identity
from .robust_data import collect_sources
from .robust_research import run_study
from .robust_validation import research_plan


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history", type=Path, required=True)
    parser.add_argument("--sources", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--parameters", type=Path)
    parser.add_argument("--baselines-only", action="store_true")
    parser.add_argument("--allow-current-tiers", action="store_true")
    parser.add_argument("--study", choices=("robust", "m15-exit-sweeps"), default="robust")
    args = parser.parse_args(argv)
    args.output.mkdir(parents=True, exist_ok=True)
    identity = code_identity()
    from .robust_exit_sweeps import sweep_plan, run_exit_sweeps
    parameters = ResearchConfig(**(json.loads(args.parameters.read_text()) if args.parameters else {}))
    atomic_write_json(args.output/"pipeline_manifest.json", {
        "started_utc": datetime.now(UTC).isoformat(), "code": identity,
        "parameters": asdict(parameters), "study": args.study,
        "plan": sweep_plan(parameters) if args.study == "m15-exit-sweeps" else research_plan(),
        "current_tiers_authorized": args.allow_current_tiers,
    })
    start = int(datetime(2026, 1, 1, tzinfo=UTC).timestamp())
    end = int(datetime(2026, 12, 10, tzinfo=UTC).timestamp())
    try:
        for attempt in range(2):
            atomic_write_json(args.output/"pipeline_status.json", {
                "status": "COLLECTING_MARKET_DATA", "attempt": attempt+1,
                "historical_margin_verified": False, "updated_utc": datetime.now(UTC).isoformat(),
            })
            sources = collect_sources(args.history/"resume_status.json", args.sources, start, end)
            blocked = {s: row for s, row in sources.items() if row["status"] == "blocked"}
            if not blocked:
                break
            if attempt == 0:
                time.sleep(60)
        if blocked:
            atomic_write_json(args.output/"pipeline_status.json", {
                "status": "BLOCKED_MARKET_DATA", "blocked": blocked,
                "updated_utc": datetime.now(UTC).isoformat(),
            })
            return 2
        if code_identity() != identity:
            raise RuntimeError("Research sources changed during data collection; restart with the final code identity")
        atomic_write_json(args.output/"pipeline_status.json", {
            "status": "RUNNING_RESEARCH", "historical_margin_verified": False,
            "updated_utc": datetime.now(UTC).isoformat(),
        })
        result = run_exit_sweeps(args) if args.study == "m15-exit-sweeps" else run_study(args)
        atomic_write_json(args.output/"pipeline_status.json", {
            "status": "RESEARCH_COMPLETE_PROVISIONAL" if result == 0 else "RESEARCH_BLOCKED",
            "exit_code": result, "historical_margin_verified": not args.allow_current_tiers,
            "production_selection": None, "updated_utc": datetime.now(UTC).isoformat(),
        })
        return result
    except Exception as exc:
        atomic_write_json(args.output/"pipeline_status.json", {
            "status": "FAILED", "error": str(exc), "traceback": traceback.format_exc(),
            "updated_utc": datetime.now(UTC).isoformat(),
        })
        raise


if __name__ == "__main__":
    raise SystemExit(main())
