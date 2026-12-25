## Host git takes less from a worktree that a container had

With container isolation, the worktree's `.git` pointer file is now read-only in
the container. Afterwards, host git in that worktree takes the repository from
the main checkout and runs no hooks of any kind and no filesystem monitor there.
Git does not work in a nested repository whose git directory is outside the main
checkout's, so a few commands fail where one is present. Cleanup keeps a
worktree that holds a nested repository and does not salvage it: there is no
salvage branch or patch, and the work stays in the worktree. None of this
applies to agents without a container.

Container isolation now needs a git that passes a check of this protection,
which Bernstein runs when it first gives a worktree to a container (git older
than 2.31 does not pass). If the check fails, the worktree is not registered
with a repository above it, or the protection cannot be written, the agent does
not start and its task fails with the reason. A single-cell run does not queue
the task again while the orchestrator keeps running; a run with several cells,
or a restarted orchestrator, can try it again and is refused again. Bernstein
does not run that agent without a container instead. Install git 2.31 or later,
or turn container isolation off on purpose.

The same happens while the host's git settings define a filter, diff or merge
driver, `diff.external` or `GIT_EXTERNAL_DIFF`, since `.gitattributes` in the
worktree could select it. The drivers that `git lfs install` writes are
accepted and work as before, and so is the `astextplain` text converter that
Git for Windows ships. The reason names the settings to remove.
