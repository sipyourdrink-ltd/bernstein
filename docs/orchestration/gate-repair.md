# Merge-gate repair

When the merge gate (lint + affected tests) fails on a finished branch in
the reap-and-merge path, the orchestrator seeds exactly one bounded repair
task on the same branch before falling through to the existing
reopen/permanent-fail handling.

## Why

A gate failure used to just end the run there: the branch is parked and
the exact command output that explains why lands in a log the operator
has to go excavate. That context exists at the moment of failure and was
being thrown away.

## Behaviour

| Step | Outcome |
|---|---|
| Gate fails, no prior repair attempt on this task | One repair task is created. Its description is the task's own description, then the tail (~40 lines) of the real gate output plus "make the existing tests and lint pass; do not rewrite the feature; keep the diff as small as possible". The failing worktree is preserved so the repair task resumes the same branch instead of starting a fresh one from main. Periodic worktree cleanup skips it until then. |
| Repair agent starts | It takes the preserved worktree over under its own session name: the worktree moves to `.sdd/worktrees/<session>` and its branch is renamed to `agent/<session>`, uncommitted files included. Those are the names the merge, the merge gates and cleanup look up, so the repair is gated on its own work and merged from its own branch. Crash-recovery resumes take a preserved worktree over the same way. If the agent fails to start, the worktree goes back to its old name, so the next attempt still finds it. |
| Repair task's own gate check passes | The branch proceeds through the normal gate/merge path -- no special-casing, it is just a task that passed. Tasks that depend on the original can start. |
| Repair task's own gate check also fails | No second repair is scheduled (the repair task's metadata already carries `gate_repair_attempted`); it goes through the existing reopen/permanent-fail budget. An attempt after that starts from main and still has the whole task description. |
| Original (pre-repair) task | Failed with a reason pointing at the repair task id. The repair is its next retry: it has the same title, `retry_of` and `original_task_id` in its metadata, and `retry_count` one higher. The original is therefore not retried beside its repair, also after an orchestrator restart, and the repair uses one attempt of the retry budget. |

## Configuration

| Key | Type | Default | Meaning |
|---|---|---|---|
| `gate_repair_enabled` (top-level `bernstein.yaml`, threaded to `OrchestratorConfig.gate_repair_enabled`) | bool | `true` | Master switch. |
| `BERNSTEIN_GATE_REPAIR` | env | unset | Overrides the config value at runtime. Accepts `1/true/yes/on/enable/enabled` and `0/false/no/off/disable/disabled` (case-insensitive); any other value is ignored and the config value applies. |

```yaml
# bernstein.yaml
gate_repair_enabled: true
```

## Module

`bernstein.core.tasks.task_lifecycle`

| Symbol | Purpose |
|---|---|
| `_gate_repair_enabled` | Resolves the switch (env override, then config). |
| `_build_gate_repair_goal` | Builds the repair task's description from a quality-gate result. |
| `_maybe_schedule_gate_repair` | Creates the repair task and preserves its worktree; returns the new task id or `None`. |

## Tests

`tests/unit/test_gate_repair.py` covers:

- gate fails -> one repair task scheduled, its description embeds the gate
  output tail and the fix instructions.
- a task whose metadata already carries a repair attempt schedules no
  second one.
- a passing gate result schedules nothing.
- the switch, off via config or the env override, disables scheduling.
- `_reap_and_cleanup_session` preserves the worktree when a repair was
  scheduled, and still cleans up when one was not.
- against a real task server: the failed task is not retried beside its
  repair, the repair's success releases dependent tasks, and a failed repair
  spends the original's retry budget.
- periodic cleanup keeps the worktree a repair is waiting for, and a task that
  resumes a worktree is not split into subtasks.
