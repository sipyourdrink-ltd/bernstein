## Host git takes less from a worktree that a container had

With container isolation, the worktree's `.git` pointer file is now read-only in
the container. Afterwards, host git in that worktree takes the repository from
the main checkout and runs no hooks of any kind and no filesystem monitor there.
Git does not work in a nested repository whose git directory is outside the main
checkout's, so a few commands fail where one is present. Cleanup keeps a
worktree that holds a nested repository and does not salvage it: there is no
salvage branch or patch, and the work stays in the worktree. Agents without a
container work as before.
