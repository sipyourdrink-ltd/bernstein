# Worktrees CLI (`bernstein worktrees`)

Audience: operators with a `.sdd/runtime/worktrees/` (or legacy
`.sdd/worktrees/`) tree that has accumulated orphans after kills,
crashes, or aborted experiments.

## Overview

`bernstein worktrees` inspects and reaps worktrees the orchestrator
left behind. The **project workspace** is the project root the command
inspects; a **task worktree** is an individual checkout managed beneath
that workspace. The classifier in
`src/bernstein/core/worktrees/classifier.py` is the single source of
truth for state. The CLI module
(`src/bernstein/cli/commands/worktrees_cmd.py`) handles I/O:
rendering the table, holding the GC lock, prompting the operator,
appending a tamper-evident `worktree.reap` event to the HMAC audit
chain (see [Audit trail](#audit-trail)), and emitting the `worktree.gc`
lifecycle event for plugins.

The tool honours both the spec layout (`.sdd/runtime/worktrees/`) and
the legacy layout (`.sdd/worktrees/`) the `WorktreeManager` currently
produces. `list` reads **one layout only**: it uses
`.sdd/runtime/worktrees/` when that path is a directory, otherwise it
falls back to `.sdd/worktrees/`. The existence of the preferred directory
is decisive even when it is empty; entries in the legacy directory are
not merged in. If the preferred path is absent or is a regular file, the
legacy path is selected instead. If the selected path is not a directory,
`list` reports no worktrees there.

Within the selected directory, entries are considered in ascending
lexicographic name order. Only immediate child directories are listed;
hidden entries (including `.locks`), ordinary files, and the `locks`
bookkeeping directory are omitted.

`list` is read-only. For example, inspect a project and request JSON
without changing its worktrees:

```sh
bernstein worktrees list --workdir /path/to/project --json
```

## Inspecting a parallel run graph

`bernstein worktrees graph FANOUT_ID` displays a sealed parallel run
receipt. Each branch is paired with its own run record using the supplied
session-to-run mapping. A branch without a matching run ID remains
`unresolved`; it is not reported as a failing branch.
See the [command reference](../reference/cli-reference.md#bernstein-worktrees-graph)
for receipt selection, `--run-id SESSION=RUN`, and output options.

## State machine

| State | Rule |
|-------|------|
| `active` | Task record exists at `.sdd/runtime/pids/<sid>.json` AND `os.kill(pid, 0)` succeeds. |
| `orphan` | Directory exists but no task record. |
| `stale` | Task record exists but PID is dead AND last trace mtime > 24h ago. |
| `corrupt` | Directory exists but the `.git` anchor is missing. |

Priority on conflicts: `corrupt > orphan > stale > active`. A dead PID
with a fresh trace stays `active` to avoid racing a restart.

## Unsaved-work safety

Reaching a terminal state (`orphan`/`stale`/`corrupt`) is necessary but
not sufficient for a reap. Before a worktree is considered reapable the
classifier probes its git state *inside the worktree itself*:

- `git status --porcelain` - any uncommitted change (tracked or
  untracked) marks the worktree as holding unsaved work.
- `git merge-base --is-ancestor HEAD <integration-branch>` (default
  `main`, with an upstream-ahead fallback) - if the worktree branch has
  commits that are not reachable from the integration branch they are
  unmerged work that a reap would destroy.

A worktree that holds unsaved work is **not reapable** and `gc` skips it
with an operator-visible message naming the directory. This matches the
invariant the rest of the codebase already enforces (the `maintenance`
command preserves unmerged branches by default). A missing PID record -
the trigger for `orphan` - is exactly the crash-recovery case where
committed-but-unmerged work is most likely stranded, so "no PID record"
is never treated as "safe to delete".

A `corrupt` worktree has no readable `.git` and cannot be probed: it is
reapable only when its directory is empty of files, otherwise it is
preserved for manual handling. Any git probe that cannot decide
(timeout, missing ref) errs toward preserving the worktree - the guard
only ever blocks deletion, it never deletes more.

During apply, GC rechecks each selected path under its lock immediately
before recording the removal decision. Edits, unmerged commits, or a
resumed worker that appeared after the preview cause an audited skip.
New worktrees created after the preview are never added to that selection.
`--force-unsaved` covers only worktrees already identified as unsaved in
the confirmed selection. It cannot override the classifier's active state
(including a dead PID with a recent trace). This is a best-effort recheck: the GC lock
coordinates GC runs, not arbitrary editors writing during removal.

## CLI

```text
bernstein worktrees list   [--workdir DIR] [--json] [--no-size]
bernstein worktrees gc     [--workdir DIR] [--apply] [--yes] [--dry] [--force-unsaved]
bernstein worktrees unlock [--workdir DIR] [--force] [--json]
```

- `list` - tabular dump with path, task id, state, age, size, PID. Use
  `--json` for scripting. The JSON `reapable` field already reflects the
  unsaved-work veto. For large trees, `--no-size` skips the recursive byte
  count. The table shows `?` and JSON reports `"size_bytes": null`. Git
  checks for unsaved work still run. Garbage collection and its audit
  records continue to use the usual byte count.
- `gc` previews eligible worktrees by default. Use `--apply` to remove them
  after confirmation, or `--yes` to apply without prompting. `--dry`
  (alias `--dry-run`) forces a preview even with either apply flag.
- `--force-unsaved` - also reap worktrees that hold unsaved work
  (uncommitted changes or unmerged commits). **Dangerous:** this
  destroys the only copy of that work. It requires a second explicit
  confirmation (unless `--yes` is also passed) and mirrors the
  `maintenance` command's `--force`. The reap is recorded with
  `forced=true` in the audit trail.
- `unlock` - inspect and clear a stuck GC lock. It reports who holds the
  lock (pid, liveness, age) and removes it when the owner process is gone;
  pass `--force` to clear a lock whose owner still looks alive. The unlock
  is recorded as a `worktree.gc_unlock` event in the audit trail, so a
  manual recovery is never silent.

## GC lock

A single-file lock at `.sdd/runtime/worktree-gc.lock` is held via
`O_EXCL` for the duration of `gc`. The lock file records the owner pid and
start time, and is released on exception.

A lock left behind by a crashed or killed `gc` is reclaimed automatically on
the next run once its owner process is gone (or the lock is older than a
generous bound), so a crash no longer wedges future runs. Exit code `2`
still indicates a genuine collision with a live, recent `gc`. To inspect or
clear a lock by hand, use `bernstein worktrees unlock`.

## Lifecycle event

During apply, `gc` sends a best-effort `worktree.gc` notification to
`post_archive` handlers when a plugin `HookRegistry` is installed. It
sends one after the remover returns for each target and one after
recording each unsaved-work skip. The handler environment includes:

| Key | Value |
|-----|-------|
| `BERNSTEIN_WORKTREE_GC_EVENT` | `worktree.gc` |
| `BERNSTEIN_WORKTREE_GC_REAPED` | `1` when the remover reports successful directory removal during apply. `0` for a safety skip, an already absent path, or a removal error. |
| `BERNSTEIN_WORKTREE_GC_UNSAVED` | `1` when the row indicates unsaved work, otherwise `0`. |
| `BERNSTEIN_WORKTREE_GC_DRY_RUN` | `0` for CLI apply. |

A removal error can leave a partially removed directory. Git metadata
pruning is best-effort. CLI previews return before locking, audit writes,
removal and hook dispatch. See the audit trail for the durable record of
the pre-action decision.

## Audit trail

During apply, `gc` appends one event to the HMAC-chained audit log
under `.sdd/audit/` for each selected target before attempting removal.
It also appends one per worktree skipped for safety. These writes take
place even when the CLI runs standalone.

| Field | Value |
|-------|-------|
| `event_type` | `worktree.reap` |
| `actor` | `worktrees-gc` |
| `resource_type` | `worktree` |
| `resource_id` | session id (worktree directory basename) |

The `details` payload records `state`, `task_id`, `path`, `size_bytes`,
`age_seconds`, `last_trace_mtime`, `head_sha`, `dirty`, and
`has_unsaved_work` (the classifier's veto). `reaped=true` records
selection for removal before the attempt. `reaped=false` records an
unsaved-work or newly active-worktree skip. `forced` records the force option for a selected
target. CLI apply records `dry_run=false`.

**Pre-action fingerprint.** `head_sha` records the available Git HEAD
before a removal attempt, and `dirty` reflects `git status --porcelain`
at that point. Either field may be `null` when Git cannot determine it.

**Fail-closed contract.** If an audit append fails, `gc` propagates the
error, skips removal and notification for that row, and stops before
processing any later rows.

Verify and inspect the reap events:

```bash
bernstein audit verify-hmac                       # exits non-zero on any tamper
bernstein audit query --event-type worktree.reap  # list reap events
```

## Run helpers (not yet captured by gc)

`bernstein.core.worktrees.run_helpers` can save the scripts an agent
wrote and executed in a worktree before that worktree is destroyed.
`bernstein worktrees gc` does not call it yet: no adapter emits the
journal rows it reads, and nothing maps a reaped worktree to its run id.
Until both land, `gc` deletes helper scripts along with the worktree.

What it does when called for a run:

- **Classification** reads only the run journal. A path is a helper when
  a `file_create` row is followed by at least one `file_execute` row. A
  file that was created but never executed is scaffolding and is ignored.
  An execute with no earlier create (a pre-existing tool) is ignored.
  Absolute, drive-qualified, `~` and `..` paths are refused.
- **Exit codes.** A helper that exited non-zero still counts, because a
  reproduction harness is meant to fail. An execution with no exit code
  is recorded as `null` (unknown), never as `0`.
- **Capture** stores the file bytes in `.sdd/cas`. A symlink or path
  that resolves outside the worktree is skipped. A failure on one helper
  is logged and the others are still captured.
- **Record.** Each capture appends one row to
  `.sdd/runs/<run_id>/run_helpers.jsonl`: path, origin step (journal
  index of the first create), execution count, exit codes, trust class
  `agent_authored`, content hash, and the journal head it was classified
  from. The record is also stored in `.sdd/cas` under its own SHA-256, so
  two helpers with identical bytes keep separate records.
- **The run journal is never written.** A finalized run has sealed its
  journal head, and appending to it would make `bernstein seal` refuse
  the run.

`bernstein runs helpers <run-id>` lists a run's records (`--json` for
machine-readable rows). It leaves out any row whose record hash no
longer recomputes.

## TUI integration

The TUI's `WorktreeListPanel` refreshes the same classifier output
every 10 seconds and uses `count_reapable()` to drive the status-bar
badge.

## Examples

Inspect what's on disk:

```bash
bernstein worktrees list
```

Preview the removal plan with the default invocation:

```bash
bernstein worktrees gc
```

Reap, with a confirmation prompt:

```bash
bernstein worktrees gc --apply
```

Reap non-interactively (CI / cron). `--yes` implies `--apply`, so an existing
script keeps working unchanged:

```bash
bernstein worktrees gc --yes
```

`--dry` forces a dry run and outranks both, so `gc --yes --dry` still previews.

JSON dump for piping into `jq`:

```bash
bernstein worktrees list --json | jq '.[] | select(.state == "orphan")'
```

## Troubleshooting

**Exit code 2 from `gc`.** A peer `gc` holds the lock. Inspect
`.sdd/runtime/worktree-gc.lock`; if its PID is dead, remove the file
and retry. Otherwise wait for the peer to finish.

**`active` row but the task already died.** Either the task record at
`.sdd/runtime/pids/<sid>.json` is stale (PID matches a recycled
process) or the last trace is fresh enough that the classifier holds
`active`. Wait 24h for the rule to flip to `stale`, or remove the
`pids/<sid>.json` file by hand.

**`corrupt` rows after a bad merge.** The classifier marks any worktree
without a `.git` anchor as corrupt regardless of task record. An empty
corrupt directory is reaped automatically. A corrupt directory that
still holds files cannot be probed for unsaved work, so `gc` preserves
it and reports it; inspect the contents, salvage anything you need, then
delete the directory by hand. `--force-unsaved` leaves it alone too: without
`.git` nothing shows whether the files are yours.

**`gc` skipped a worktree with unsaved work.** This is the safety guard:
the worktree has uncommitted changes or commits not merged into the
integration branch, or a separate repository in it has changes or commits
that are on no remote. Open the directory and commit/push or salvage the
work. Once it is clean and merged, `gc` reaps it normally. To delete it
regardless - destroying the unsaved work - rerun with `--force-unsaved`
(an extra confirmation is required).

## Task-terminal lane sweep

`bernstein worktrees sweep` (also `bernstein sandbox sweep`) lists worktrees
and audited sandbox sessions whose owning tasks are recorded finished in the
task store. All owners of a batch sandbox must be finished. A missing task
record is unknown, never proof of completion. A live PID does not hide a leak;
`worktrees list` retains its existing PID/trace display rules.

Only worktree lanes can be removed. Sandbox lanes are marked **report only
(removal: #6571)** in the preview and remain untouched by apply, regardless of
approval. Sweep never stops or removes a container. Sandbox contents and
process liveness are not probed; their unsaved-work value is `null` (`?`), not
`false`. Sandbox removal is a separate workflow tracked by #6571.

```bash
bernstein worktrees sweep --workdir .
bernstein sandbox sweep --json
bernstein sandbox sweep --measure-disk
bernstein worktrees sweep --apply --removal-approval removal.json
```

The default and `--dry-run` are read-only, including no audit writes, signing
keys or GC lock creation. `--dry-run` outranks `--apply`.

Rows include task ids, age and disk bytes. Worktree bytes are measured locally.
Text output also prints each lane's full resource id and removal status on a
plain line after the table, so narrow terminals do not split or truncate ids.
Sandbox disk usage is `null` (`?` in the table) unless `--measure-disk` is passed
and the backend implements `leaked_session_size_bytes(session_id)`. Docker
reports writable-layer bytes, excluding shared images and external volumes.
Measurement never creates or resumes a session. Other backends report unknown.

Removal uses the existing destructive-operation approval model in a separate
`removal` class. The preview prints `lane.remove:<digest>` as the exact request
`operation`; JSON rows carry it as `removal_operation`. The digest binds the
worktree resources, paths, task owners and recorded lifetimes. Sandbox rows
are excluded from the digest and the removal set; changes to report-only
sandboxes do not change the approved worktree operation. `removal.json` contains
`request` (the serialized `ApprovalRequest`) and `responses` (serialized
`ApprovalResponse` objects) from the approval workflow. At least two distinct
approvers must approve that request before its expiry; any denial vetoes it.
This is separate from ordinary execution approval. A file from a different
preview does not authorize this plan. For example, its shape is:

```json
{
  "request": {
    "request_id": "removal-request-id",
    "operation": "lane.remove:<digest from preview>",
    "reason": "remove reviewed leaked lanes",
    "requester": "operator",
    "channels": ["cli"],
    "created_at": "2026-11-07T12:00:00+00:00",
    "expires_at": "2026-11-07T12:05:00+00:00",
    "required_approvals": 2
  },
  "responses": [
    {"request_id": "removal-request-id", "channel": "cli", "approver": "owner", "approved": true, "timestamp": "2026-11-07T12:01:00+00:00"},
    {"request_id": "removal-request-id", "channel": "cli", "approver": "reviewer", "approved": true, "timestamp": "2026-11-07T12:02:00+00:00"}
  ]
}
```

Under the shared GC lock, removal verifies the source audit chain and
recomputes the full worktree removal digest before the first deletion. A
changed plan aborts without deleting any worktrees. It also rereads task
status and ownership before each deletion. Unsaved work and live worker PIDs
veto worktree removal, including for corrupt directories. Both checks run
again immediately before removal, on a best-effort basis: workers do not take
the GC lock, so a write or spawn after the final check can race with deletion.
Vetoed worktrees remain listed and their skipped outcomes are journaled.
Sweep does not accept `--force-unsaved`; that flag belongs only to the separate
legacy `gc` workflow. Every worktree intent, skip and result is recorded as
`lane.remove`, naming `task_ids`, `approval_class` and `removal_approval_id`.
An audit append failure before deletion prevents it. Report-only sandboxes
produce no removal intent or `sandbox.session_destroy` event.

Apply reports worktrees as `removed`, `skipped`, `failed`, or `not_attempted`;
sandboxes remain `report_only`, with reason `report only (removal: #6571)`.
JSON keeps the listing shape and adds `removal_status`, plus `removal_reason`
for a skip or report-only row, or `removal_error` for a failure. If a worktree
fails, the sweep stops, reports earlier removals and all remaining lanes, and
exits 1; it does not claim an atomic rollback. If deletion succeeds but the
following audit append fails, the outcome remains `removed` with its audit
error, and the command still exits 1. A fully vetoed plan exits 0 with `0
removed`; automation must inspect `removal_status` to distinguish that outcome.
