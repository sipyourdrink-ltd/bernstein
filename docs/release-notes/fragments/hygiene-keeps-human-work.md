## Keep local edits and unregistered directories during cleanup

Hygiene used to reset every tracked file marked `skip-worktree`, which discarded
local settings and filled in sparse checkouts. It also deleted any directory under
`.sdd/worktrees` that git no longer listed, with the files in it. The stale sweep,
shutdown and `worktrees gc` had similar gaps.

- Hygiene replaces only a `CLAUDE.md` that Bernstein wrote. A hash in the file shows
  whether it was edited since; an edited one stays, and the log says so. A file from
  an older version has no hash, so it is copied to `.sdd/runtime/salvage/` first. So is
  a version that was staged.
- A directory that git does not list is removed only when it holds nothing but runner
  state, which moves to `.sdd/runtime/salvage/`.
- Changes hidden by `skip-worktree` or `assume-unchanged` are salvaged before a
  worktree is removed.
- A worktree stays when its changes cannot be read or saved completely, when its `.git`
  file is gone or belongs to another repository, when a submodule in it has changes or
  commits that are on no remote, or when it has commits that are on no branch. The copy
  in `.sdd/runtime/salvage/` now includes binary changes, files in new directories,
  versions that were only staged, both sides of unresolved merge conflicts and the
  exact bytes of changed files. A drain writes this copy before it commits.
- An incremental merge refuses to overwrite hidden changes and files that git does not
  track or ignores. It commits only the files it was asked for; what else is staged in
  the checkout stays staged.
- Copying a runner log no longer overwrites another file at the destination, unless
  that is an earlier, shorter copy of the same log.
- Pruning, hygiene and `worktrees gc` leave a worktree alone while another live process
  uses it.
- Files under `.sdd/runtime` that the repository tracks are not removed, also on a
  hard stop and by the retention of old logs. This holds when the name on disk differs
  in case, or when a directory in the path is a link.
- A file or directory that cannot be read no longer stops the cleanup. It stays.
- A process that Bernstein may not signal counts as running.
- `bernstein cleanup` counts only the worktrees it removed and names the others.

Files that `.gitignore` matches are still removed together with their worktree. A
difference only in line endings that `.gitattributes` normalizes does not count as a
change, neither here nor in an incremental merge.
