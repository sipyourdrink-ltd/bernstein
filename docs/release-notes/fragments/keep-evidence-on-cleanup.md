## Cleanup keeps the agent's log and its unsaved work

When a task finished, its worktree was removed together with the only copy of
the agent's log. The log is now kept in `.sdd/runtime/agent_logs/<session>/`
for the last 200 sessions. `bernstein stop` deleted uncommitted work in
worktrees whose agent had already died. It now saves that work to
`salvage/<session>` first, and does not remove a worktree it cannot save.

Periodic cleanup deleted the worktrees of running agents when `.sdd` was a link
to another directory, or when git failed to list the worktrees. It no longer
does.
