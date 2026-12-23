## Keep local edits and unregistered directories during cleanup

Hygiene used to reset every tracked file marked `skip-worktree`, which discarded
local settings and filled in sparse checkouts. It also deleted any directory under
`.sdd/worktrees` that git no longer listed, with the files in it. The stale sweep,
shutdown and `worktrees gc` had similar gaps.

- Hygiene replaces only a `CLAUDE.md` that Bernstein wrote. A hash in the file shows
  whether it was edited since; an edited one stays, and the log says so. A file from
  an older version has no hash, so it is copied to `.sdd/runtime/salvage/` first.
- A directory that git does not list is removed only when it holds nothing but runner
  state, which moves to `.sdd/runtime/salvage/`.
- Changes hidden by `skip-worktree` or `assume-unchanged` are salvaged before a
  worktree is removed.
- A worktree stays when its changes cannot be read or saved completely, when its `.git`
  file is gone, or when a submodule in it has changes or commits that are on no remote.
  The copy in `.sdd/runtime/salvage/` now includes binary changes, files in new
  directories and versions that were only staged.
- An incremental merge refuses to overwrite hidden changes and files that git does not
  track or ignores.
- Copying a runner log no longer overwrites another file at the destination.
- Pruning, hygiene and `worktrees gc` leave a worktree alone while another live process
  uses it.
- Files under `.sdd/runtime` that the repository tracks are not removed, also on a
  hard stop.

Files that `.gitignore` matches are still removed together with their worktree. A
difference only in line endings that `.gitattributes` normalizes does not count as a
change, neither here nor in an incremental merge.
