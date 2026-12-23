## Keep local edits and unregistered directories during hygiene

Hygiene used to reset every tracked file marked `skip-worktree`, which discarded
local settings and filled in sparse checkouts. It also deleted any directory under
`.sdd/worktrees` that git no longer listed, with the files in it. Now it restores
only the `CLAUDE.md` that Bernstein itself wrote, and it keeps such a directory
and names it in the log when it holds anything besides Bernstein's own state.
