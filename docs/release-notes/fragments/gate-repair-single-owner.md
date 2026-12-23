## A failed merge gate starts one agent, not two

When a merge gate failed, the repair task ran on the finished branch while the
failed task was also retried from scratch. A successful repair did not release
the tasks waiting for the original, and worktree cleanup could delete the branch
before the repair started. The repair is now the task's next retry: it uses one
attempt of the retry budget, and dependent tasks start when it succeeds.
