## Host git takes less from a worktree that a container had

With container isolation, the worktree's `.git` pointer file is now read-only in
the container. Afterwards, host git in that worktree takes the repository from
the main checkout, runs no commit hooks or filesystem monitor there, and does
not look for changes inside nested repositories. Cleanup keeps a worktree that
holds a nested repository. Agents without a container work as before.
