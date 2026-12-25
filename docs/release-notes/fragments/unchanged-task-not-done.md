## A task whose agent changed nothing is no longer recorded as done

A task without completion signals was done as soon as its agent said so or
exited 0, even when nothing in its worktree had changed. Such a task is now
retried with that reason, and fails once its retries are spent. Planning,
review and research may still end without a change. `bernstein status` shows why
a task failed. A retried task keeps its
artifact spec.

If an agent with several tasks had its branch merged, the reason for another of
those tasks names that merge commit, which may already contain the work.
