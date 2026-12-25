## The quiet-log check watches the agent's own worktree

The check that shuts down agents with a silent log looked for Git activity in
the main checkout. Uncommitted files there kept every agent alive, and a commit
in an agent's own worktree did not count, so a working agent could be told to
exit. The check now looks at the agent's worktree and counts new commits and
file changes since its previous sample. Uncommitted files that no longer change
do not keep a stuck agent alive.
