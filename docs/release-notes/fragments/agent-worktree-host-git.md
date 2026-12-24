## Host git takes less from a worktree that a container had

With container isolation, the worktree's `.git` pointer file is now read-only in
the container. Afterwards, host git in that worktree takes the repository from
the main checkout and runs no hooks of any kind and no filesystem monitor there.
Git does not work in a nested repository whose git directory is outside the main
checkout's, so a few commands fail where one is present. Cleanup keeps a
worktree that holds a nested repository and does not salvage it: there is no
salvage branch or patch, and the work stays in the worktree. Agents without a
container work as before.

Container isolation now needs a git that passes a check of this protection,
which Bernstein runs when it first gives a worktree to a container (git 2.31 or
later is needed). If the check fails, or the worktree is not registered with a
repository above it, no container is started and the reason is logged. The
agent then runs without a container, recorded as an isolation downgrade; where
the container runtime was named with `--sandbox`, the spawn fails instead.
