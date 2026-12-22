## Cluster workers report only verified exits and new work

`bernstein worker` read the exit status of an agent only when it reaped the
process itself. When another thread reaped it first, a killed agent could be
reported as a completion. The worker now keeps the process handle and reads the
real exit code. An agent whose exit status cannot be read is not a success.

Delivery is judged against the worktree as the agent found it, after
`worktree_setup` ran. An agent that changed nothing, or committed only what
setup produced, fails its task, unless it already completed the task itself (a
review or analysis task that needs no commit).

A completion or failure report that the server did not take (network error,
401, 403, 408, 429 or 5xx) is sent again on the next poll, and once more at
shutdown.

A report now applies only to the claim it came from. `POST /tasks/{id}/complete`
and `/fail` accept an optional `expected_claimed_at` and answer 409 when the
task is no longer under that claim. This includes a task that went back to the
pool, for example after the node was evicted or the server restarted: the late
report is dropped and the task runs again. Requests without the field behave as
before.

Worker spawns also apply `worktree_setup` from `bernstein.yaml`, as
orchestrator spawns do. `setup_command` runs on a worker only in a trusted
workspace: run `bernstein trust` there. A trust record that git tracks is
ignored. `symlink_dirs` and `copy_files` apply without trust.

In every agent worktree, on workers and orchestrators:

- a `copy_files` entry whose source resolves outside the repository is no
  longer copied;
- the exclude entry names the copied file, also when its source is a symlink;
- the links that `symlink_dirs` creates are excluded from commits, because a
  `.venv/` ignore rule does not match a symlink.

The new `--withhold-agent-token` flag
(`BERNSTEIN_WORKER_WITHHOLD_AGENT_TOKEN`) removes the worker's bearer token and
cluster secret from the agent's environment. The agent's own task-scoped token
is not affected.
