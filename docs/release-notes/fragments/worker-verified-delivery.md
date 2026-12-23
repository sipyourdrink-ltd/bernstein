## Cluster workers no longer report a crashed agent as a completion

`bernstein worker` read the exit status of an agent only when it reaped the
process itself. When another thread reaped it first, a killed agent could be
reported as a completion. The worker now reads the exit code from the process
handle, also waiting for it for a few seconds when it is stopping. An agent
whose exit status cannot be read is a failure.

The new `--withhold-agent-token` flag
(`BERNSTEIN_WORKER_WITHHOLD_AGENT_TOKEN`, off by default) keeps the worker's
bearer token and cluster secret out of the agent's environment. With the flag
on, an agent that exits 0 but leaves no work on its branch is not pushed and its
task fails. Review or analysis tasks that need no commit therefore fail too.
Commits merged from the workspace's checked-out branch or from `origin/HEAD`
are not work. Neither are runtime files, or setup files that still hold what
the spawn wrote.

The flag does not isolate the agent. It still gets a task-scoped token, which a
server that shares the worker's `.sdd/auth` directory accepts.
