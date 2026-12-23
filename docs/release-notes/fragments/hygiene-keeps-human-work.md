## Keep local edits and unregistered directories during cleanup

Hygiene used to reset every tracked file marked `skip-worktree`, which discarded
local settings and filled in sparse checkouts. It also deleted any directory under
`.sdd/worktrees` that git no longer listed, with the files in it. The stale sweep,
shutdown and `worktrees gc` had similar gaps.

- Hygiene replaces only a `CLAUDE.md` that Bernstein wrote. A hash in the file shows
  whether it was edited since; an edited one stays, and the log says so. A file from
  an older version has no hash, so it is copied to `.sdd/runtime/salvage/` first.
- A directory that git does not list is removed only when everything in it is named
  after its session.
- Changes hidden by `skip-worktree` or `assume-unchanged` are salvaged before a
  worktree is removed, and an incremental merge no longer overwrites them.
- Files under `.sdd/runtime` that the repository tracks are not removed.
