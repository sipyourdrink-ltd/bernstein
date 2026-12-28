## Keep local edits and unregistered directories during cleanup

Hygiene used to reset every tracked file marked `skip-worktree`, which discarded
local settings and filled in sparse checkouts. It also deleted any directory under
`.sdd/worktrees` that git no longer listed, with the files in it. The stale sweep,
shutdown and `worktrees gc` had similar gaps.

- Hygiene and the quality gates replace only a `CLAUDE.md` that Bernstein wrote and
  nobody edited; a hash in the file shows that. An edited one stays, and so does one
  while another version is staged or in conflict. If a killed run of an older version
  left its `CLAUDE.md` in the checkout, there is no hash, so it stays too. The log then
  gives the command that restores yours.
- An agent that runs in the main checkout, without a worktree, no longer replaces a
  `CLAUDE.md` with changes that are not committed. It then works from its prompt alone.
- A directory that git does not list is removed only when it holds nothing but runner
  state, which moves to `.sdd/runtime/salvage/`.
- Changes hidden by `skip-worktree` or `assume-unchanged` are salvaged before a
  worktree is removed.
- A worktree stays when its changes cannot be read or saved completely, when its `.git`
  file is gone or belongs to another repository, when a submodule in it has changes or
  commits that are on no remote, or when it has commits that are on no branch. The copy
  in `.sdd/runtime/salvage/` now includes binary changes, files in new directories,
  versions that were only staged, both sides of unresolved merge conflicts and the
  exact bytes of changed files. A drain and the cleanup of a finished session write
  this copy before they commit.
- A worktree also stays when a merge or rebase in it holds an autostash, or when a
  separate repository anywhere in it has changes, stashes or commits that are on no
  remote. A remote inside the same worktree does not count, unless it is a bare
  repository. A clean clone that a build tool made goes with the worktree, also a shallow
  one. A bare repository with commits keeps the worktree, unless the project tracks every
  file of it or all of the commits came from a remote.
- Bernstein looks at a worktree once more right before it deletes it. What you saved
  there while the copy was made or a commit hook ran is saved as well, or the worktree
  stays. A save during the deletion itself can still be lost.
- A worktree in which files keep changing stays, and is not copied again at every pass.
- A worktree that stays adds its history to the graveyard once, not at every start.
- When the graveyard cannot take the commits of an `agent/*` branch, the branch stays. A
  second entry for a session in the same second no longer replaces the first one.
- When a session name is used again, its earlier `salvage/<session>` branch is kept as
  `salvage/<session>-earlier-<commit>`, and an earlier rescue ref is not overwritten.
- When some of the work of an accepted task cannot be committed, or git does not show it,
  the task is not recorded as merged, and its progress log says what is missing. State
  that an adapter keeps below `.sdd/` or in the local settings of Claude Code does not
  count as such work.
- New files that only Bernstein hides from git, such as `.env` or `auth/login.py`, are
  saved with the rest. Files that Bernstein put there are not. In a worktree that you made
  inside one of Bernstein's, such a file keeps the outer worktree.
- Bernstein no longer aborts a merge, rebase, cherry-pick or revert that you have in
  progress in the main checkout. It does not merge there until you are done.
- Returning taken tickets to the backlog no longer deletes or overwrites another ticket
  with a similar name.
- `bernstein stop` removes a worktree under `.claude/worktrees` only when it is on the
  branch `agent/<name of the directory>`.
- Worktrees that are kept after a restart move with their git data, and one that a live
  process uses is not moved.
- An incremental merge refuses to overwrite hidden changes and files that git does not
  track or ignores. It commits only the files it was asked for, as the agent committed
  them; what else is staged in the checkout stays staged.
- Copying a runner log no longer overwrites another file at the destination, unless
  that is an earlier, shorter copy of the same log.
- Pruning, hygiene and `worktrees gc` leave a worktree alone while another live process
  uses it.
- Files under `.sdd/runtime` that the repository tracks are not removed, also on a
  hard stop and by the retention of old logs. This holds when the name on disk differs
  in case, or when a directory in the path is a link.
- A file or directory that cannot be read no longer stops the cleanup. It stays. A file
  name that is not UTF-8 no longer stops `worktrees gc` and `worktrees list`, and a ticket
  that is not UTF-8 no longer stops the shutdown or the intake of other tickets.
- A program on the computer with an argument that is not UTF-8 no longer keeps the
  shutdown from telling the agents to save their work.
- A process that Bernstein may not signal counts as running.
- `bernstein cleanup` counts only the worktrees it removed and names the others.
- Bernstein no longer lets git forget a worktree that is there but cannot be reached, for
  example without permission or behind a link to a disk that is not mounted. Staged versions
  and commits on no branch were lost that way. Outside the repository a missing directory
  can be on such a disk too, so git keeps its record until you run `git worktree prune`.
- A worktree that you made yourself below `.sdd/worktrees`, or in a directory that it
  links to, stays, with the files that `.gitignore` matches. Bernstein now marks the
  worktrees it makes. One without a mark is removed only when it has Bernstein's exclude list
  or is on an `agent/*` or `salvage/*` branch, and that branch or the one it started on has
  the name of its directory. `worktrees gc --force-unsaved` leaves the others alone as well, and any directory
  with files in it that has no working `.git`. Delete such a directory by hand.

Files that `.gitignore` matches are still removed together with a worktree of Bernstein. A
difference only in line endings that `.gitattributes` normalizes does not count as a
change, neither here nor in an incremental merge.
