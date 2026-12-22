## Cluster workers report the agent's real exit code and only deliver new commits

`bernstein worker` read the exit status of an agent only when it reaped the
process itself. When another thread reaped it first, a killed agent was
reported as a completion. The worker now keeps the process handle and reads
the real exit code. An agent branch without new commits is no longer
delivered: the task fails, unless the agent already completed it (a review
or analysis task that needs no commit).

Worker spawns also apply `worktree_setup` from `bernstein.yaml`, as
orchestrator spawns do. The new `--withhold-agent-token` flag
(`BERNSTEIN_WORKER_WITHHOLD_AGENT_TOKEN`) keeps the worker's bearer token out
of the agent's environment, so only the worker reports a task finished.
