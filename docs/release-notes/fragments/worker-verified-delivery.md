## Cluster workers report the agent's real exit code and only deliver new commits

`bernstein worker` read the exit status of an agent only when it reaped the
process itself. When another thread reaped it first, a killed agent was
reported as a completion. The worker now keeps the process handle and reads
the real exit code. An adapter that returns no process handle still has no
exit code to read; there the agent branch decides.

An agent branch without new commits is no longer delivered: the task fails,
unless the agent already completed it (a review or analysis task that needs
no commit). If the server does not answer that question, the worker asks
again instead of failing the task.

Worker spawns also apply `worktree_setup` from `bernstein.yaml`, as
orchestrator spawns do. In every agent worktree, the links that
`symlink_dirs` creates are now excluded from commits: a `.venv/` ignore rule
does not match a symlink, so `git add -A` used to commit it.

The new `--withhold-agent-token` flag
(`BERNSTEIN_WORKER_WITHHOLD_AGENT_TOKEN`) keeps the worker's bearer token out
of the agent's environment. The agent then cannot complete its own task, so a
task that ends without a commit fails.
