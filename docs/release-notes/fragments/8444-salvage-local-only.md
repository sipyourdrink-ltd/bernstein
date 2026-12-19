## Worktree recovery respects the local-only option

`salvage_worktree(..., push=False)` and `WorktreeManager(..., salvage_push=False)`
now skip the remote push while keeping the local recovery commit, branch
and filesystem patch. The default still attempts to push to `origin` (#8444).
