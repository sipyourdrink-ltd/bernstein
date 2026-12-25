## Commits from a sandboxed agent are merged

With `--sandbox docker`, an agent's commits were fetched into
`refs/remotes/sandbox/<session-id>/` and never merged, while its task was still
recorded as done. They now go through the same checks and merge as the work of a
worktree agent. A task whose commits could not be retrieved or merged is not
recorded as done.
