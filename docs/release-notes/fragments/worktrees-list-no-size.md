## Skip byte counts when listing large worktrees

`bernstein worktrees list --no-size` skips the recursive byte count and
displays `?` or a JSON `null`. Unsaved work checks and garbage collection
keep their usual behavior.
