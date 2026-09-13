"""Append the penalty / closed-trade-recording work to this run's reports.

Reads only evidence files this run produced; writes only this run's
READINESS.md, SUPERVISOR_REPORT.md, SUPERVISOR_REPORT.json and
SUPERVISION_LOG.md.  Re-running replaces the section it wrote before.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

RUN_DIR = Path(__file__).resolve().parents[1]
EVIDENCE = RUN_DIR / "evidence"
MARK_BEGIN = "<!-- penalty-and-outcome:begin -->"
MARK_END = "<!-- penalty-and-outcome:end -->"


def _replace_section(path: Path, body: str) -> None:
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    block = f"{MARK_BEGIN}\n{body.rstrip()}\n{MARK_END}\n"
    if MARK_BEGIN in text and MARK_END in text:
        head, rest = text.split(MARK_BEGIN, 1)
        _, tail = rest.split(MARK_END, 1)
        text = head + block + tail.lstrip("\n")
    else:
        text = text.rstrip("\n") + "\n\n" + block
    path.write_text(text, encoding="utf-8")


def main() -> int:
    facts = json.loads((EVIDENCE / "PENALTY_facts.json").read_text(encoding="utf-8"))
    demo = json.loads((EVIDENCE / "PENALTY_demo_e2e_evidence.json").read_text(encoding="utf-8"))
    verdicts = demo.get("verdicts", {})
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    verdict_lines = "\n".join(f"| `{name}` | {'PASS' if ok else 'FAIL'} |" for name, ok in verdicts.items())
    body = f"""## Weak-trade penalty and closed-trade recording (Bybit Spot) -- {stamp}

Scope per operator instruction: recording after close, weak-trade penalties,
verification and report. **Paused by the operator, not implemented:** the learning
tool, the TP1 partial take-profit, and the consecutive-loss trading halt.

### What exists

* `bybit_spot/penalty.py` -- a pure port of `PenaltyWatcher` for long Spot trades:
  stuck / MAE / giveback warnings, structural (swing / manipulation low) thesis
  invalidation, dealing-range and FVG escalation, strike-scaled cuts, forced full
  close at `close_strikes`, per-episode action identity, retry and reduction
  cooldowns, retry limit -> terminal (original protection retained).
* `bybit_spot_management_v1` block written by `_BybitManagementJson`
  (`TradeEngine.mqh`) and carried by `BybitBridge::QueueOpen` together with
  `trade_key`; validated strictly by the adapter (malformed block -> refused before
  any order). Absent block -> Python defaults, recorded as `python_defaults`.
* Execution: reductions run through the strategy-exit machine (cancel protection,
  market sell the cut, re-arm a native stop for the remainder). An
  attached-TP/SL trade is switched to native stop + strategy-managed target before
  its first reduction.
* `bybit_spot/outcome.py` -- `bybit_spot_trade_outcome_v1`: ledger row first-class
  (`trades.outcome_json`), file under `bybit/trade_outcomes/`, idempotent, swept
  every 60 s and at startup reconcile.
* `BYBIT_PENALTY_ENABLED` (default true), announced in the startup banner.

### Named Spot deviations from the MT5 watcher

1. A cut below the exchange minimum is raised to the minimum (`cut_raised_to_exchange_minimum`).
2. A remainder that could not carry its own stop escalates to a full close.
3. Closed-bar confirmation reads REST klines; unreadable or stale series never confirm.
4. The MT5 asset-class policy file mode is refused (`management_confirmation_mode_unsupported`).
5. Attached TP/SL cannot be re-attached to held inventory, hence the switch in the section above.

### Verification

* Python suite: **{facts['suite']}**.
* `tests/test_bybit_penalty_and_outcome.py`: {facts['new_tests']} tests; source falsification
  **{facts['mutations_caught']}/{facts['mutations_total']}** mutations caught (Python and MQL).
* Isolated MQL compile: {facts['compile']}.
* Bybit Demo end to end (`evidence/PENALTY_demo_e2e_evidence.json`), verdict
  **{demo.get('verdict')}**, mutation hosts {demo.get('mutation_hosts')}. The trigger levels were
  synthetic probe inputs; every order, fill, cancel, stop and kline is Demo's own.

| check | result |
|---|---|
{verdict_lines}

### Operator notes

* Earlier probe identities were acknowledged **only in the probe's own state database**
  (`probe_bus/.../penalty_probe.sqlite3`). The five acknowledgement rows written earlier into the
  deployed database remain; undo with `python -m bybit_spot.orphans forget --identity <id>`.
* Set the universe refresh interval in `python/.env` to 900 seconds for the 15-minute scan cadence.
"""
    if demo.get("fatal_error"):
        body += f"\n* Demo probe fatal error: `{demo['fatal_error']}`\n"
    for name in ("READINESS.md", "SUPERVISOR_REPORT.md"):
        _replace_section(RUN_DIR / name, body)
    report_path = RUN_DIR / "SUPERVISOR_REPORT.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    report["penalty_and_outcome"] = {
        "written_at": stamp,
        "paused_by_operator": ["learning_tool", "tp1_partial_take_profit", "consecutive_loss_halt"],
        "suite": facts["suite"],
        "new_tests": facts["new_tests"],
        "falsification": {"caught": facts["mutations_caught"], "total": facts["mutations_total"]},
        "mql_compile": facts["compile"],
        "demo_verdict": demo.get("verdict"),
        "demo_verdicts": verdicts,
        "demo_fatal_error": demo.get("fatal_error"),
        "demo_mutation_hosts": demo.get("mutation_hosts"),
        "trigger_inputs_synthetic": True,
    }
    report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    log = RUN_DIR / "SUPERVISION_LOG.md"
    line = (
        f"- {stamp} Penalty + closed-trade recording: suite {facts['suite']}; "
        f"{facts['new_tests']} new tests; falsification {facts['mutations_caught']}/{facts['mutations_total']}; "
        f"MQL {facts['compile']}; Demo probe verdict {demo.get('verdict')} "
        f"({sum(1 for ok in verdicts.values() if ok)}/{len(verdicts)} checks)."
    )
    text = log.read_text(encoding="utf-8").rstrip("\n")
    text = "\n".join(row for row in text.split("\n") if "Penalty + closed-trade recording:" not in row)
    log.write_text(text + "\n" + line + "\n", encoding="utf-8")
    print("reports_updated", demo.get("verdict"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
