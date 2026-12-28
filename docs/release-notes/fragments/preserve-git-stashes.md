## Preserve Git stashes during hygiene

Startup, shutdown, and `bernstein cleanup` used to clear the repository-wide
stash stack. All existing Git stashes now remain available, including when
starting from a linked worktree or running `bernstein cleanup --force`.
The fix also preserves stashes when startup refuses an invalid configuration.
