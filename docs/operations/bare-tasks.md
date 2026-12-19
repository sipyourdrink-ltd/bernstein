# Bare tasks

## Choose an entry point

Use `bernstein_create_task`, **Tasks → Create task**, or `POST /api/v1/tasks`
for an individual queued task without starting a planner. Use an
[administrative run](administrative-runs.md) when you need a named container for
several manually handled tasks: creating the run starts it empty, and you add
tasks to it separately. Its member tasks remain manually claimable and are
excluded from automatic worker launch.

Use `bernstein_create_task` to queue a brief for a worker without starting a
planner or agent. In the web UI, open **Tasks** and select **Create task** or
**New from prompt**. Enter a title and prompt, with a role if needed. A
confirmed creation opens the new task. If creation cannot be confirmed,
select **Check task** before retrying. The lookup works even when the active
list filter would hide the task. The lookup stays available if you dismiss the
dialog or reload the same tab. Select **Start a new task instead** to discard
the lookup and unlock a new submission.

The equivalent REST call is `POST /api/v1/tasks` (legacy
`POST /tasks` remains supported):

```json
{
  "title": "Prepare an internal brief",
  "description": "Summarize the reviewed findings in the internal report.",
  "role": "docs",
  "priority": 2,
  "scope": "small",
  "depends_on": []
}
```

Priority is ascending: 1 critical, 2 normal, 3 low. Scope is `small`, `medium`,
or `large`. Dependency IDs must already exist. The role defaults to `auto`
(local classification); explicit roles follow the configured role policy.
Creation preserves optional model/effort hints and existing risk/approval gates.
The server appends `task.created` to its install-local HMAC audit chain, including
the task ID, title, description, role, priority, scope and dependency IDs.

Call `bernstein_claim` with `claimer_id` and the matching `role`, then report
work with `bernstein_complete`. A dependency must actually be complete in the
task store and appear in the claim's `completed_ids`; naming an unfinished ID
does not bypass the dependency gate. Claiming updates the original TaskStore
row atomically to `claimed`. It creates no second backlog row. Completion uses
the ordinary task completion and approval policy.

Legacy `task-backlog.json` claims retain precedence for the default tenant.
Non-default tenants never access this unscoped legacy backlog. TaskStore
selection and receipt snapshots are limited to the authenticated tenant and
the caller's task scope; agent tokens cannot change their issued role.

TaskStore receipts add `backlogSource: "task_store"` and `backlogSnapshot`.
The signed `backlogHead` binds that snapshot. Offline callers can pass it to
`verify_claim_receipt(ClaimReceipt.from_wire(wire), wire["backlogSnapshot"], chain)`.
To independently reproject current disk state, load TaskStore and call
`bernstein.core.tasks.store_claim.task_claim_snapshot(store, tenant_id, task_ids)`
with the same authorized scope. As with legacy receipts, later mutations change
the current head; retain the returned snapshot for historical verification.
Legacy receipts keep their existing shape and verification inputs.

## Retry a subtask split

Send a stable, non-secret `idempotency_key` in the request body to
`POST /api/v1/tasks/self-create` or `POST /tasks/self-create`.
Choose a distinct key for each intended child in a tenant. For example,
a worker splitting its current task can send this body.

```json
{
  "parent_task_id": "parent-id",
  "title": "Check the export",
  "description": "Validate the exported row count",
  "role": "qa",
  "idempotency_key": "parent-id.check-export.1"
}
```

A new keyed request commits the child and its parent's wait together.
After a timeout, a 503 or a server restart, retry the same body and key.
A 201 returns the existing child's ID and current state if the request
already committed. A retry neither reopens a completed task nor publishes a
second creation event. A different validated body or parent using that key
returns 409. A parent that cannot enter the waiting state also returns 409
for a new split. Invalid keys return 422. Use 1–128 ASCII letters, digits,
periods, underscores, colons or hyphens, starting with a letter or digit.

This guarantee covers the primary task journal under one task server.
Keep the full journal, including the initial child record. Each new keyed
split streams a copy of the journal while holding the store lock, so allow
space and time for that copy. Use a regular file with a single link on a
local filesystem supporting atomic replacement. The server syncs the staged
file before renaming it. Directory sync is best effort. Tenant mirrors,
audit events and notifications are separate from the journal commit.
Workers still need their own safeguards for external side effects.

Omitting the key keeps the original two-step behavior, including for MCP
clients that omit it. If `parent_wait_status` is `unconfirmed`, the child
exists. Check its parent and do not submit the creation again.
