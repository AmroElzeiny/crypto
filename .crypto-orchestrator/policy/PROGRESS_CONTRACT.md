# Live progress contract

The supervisor must maintain:

`.crypto-orchestrator/runs/<run>/PROGRESS.json`

Update it at:
- supervisor start;
- work-package start;
- worker/model handoff;
- test/review start;
- work-package completion;
- escalation;
- final completion.

Required shape:

{
  "run_id": "...",
  "status": "running|reviewing|complete|escalated|blocked",
  "current_work_package": "WP1",
  "active_role": "repo_mapper|worker_fast|worker_strong|test_engineer|reviewer_logic|reviewer_exchange|supervisor",
  "active_model": "opencode-go/...",
  "completed_work_packages": ["WP0"],
  "current_action": "short factual description",
  "updated_at_utc": "ISO-8601"
}

This file is operational status, not proof. Final proof belongs in the supervisor reports.
Do not include secrets or credential values.
