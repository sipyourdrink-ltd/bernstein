## Agents in a worktree can see their signal files

The orchestrator writes `WAKEUP` and `SHUTDOWN` under the run's checkout, but
agents were told to read them relative to their own working directory, which is
normally a worktree. The instructions now point at the run's checkout. Agents
behind a container, sandbox or runtime bridge get the same relative path as
before, including when the spawn then falls back to the host. A resumed
agent's protocol skills and generated `CLAUDE.md` now name its own session
and tasks.
