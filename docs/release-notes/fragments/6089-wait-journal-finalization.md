## Wait for run journal finalization before `bernstein run --wait` exits

`bernstein run --wait` (and `--quiet`) now waits for the foreground orchestrator to record `run_completed` and finish its run-bound `.finalizing` -> `.finalized` shutdown phase before signalling `POST /shutdown` or returning a completion verdict (issue #6089).

- Defers the belt-and-braces `POST /shutdown` signal until after journal finalization is confirmed (or the post-quiescence finalization grace window expires), preserving the orchestrator's quiescence settle and finalization path.
- Bounds post-quiescence journal waiting with a 30s grace window, short-circuits immediately when the attributed orchestrator PID is positively dead, and exits non-zero (`EXIT_RUN_UNHEALTHY`) if a quiescent run never finalizes its journal.
- Binds `.finalizing`, `.finalized`, and `spawner-run-owner.json` attribution to the active run, clears stale finalization sentinels on startup, writes `.finalizing` before `run_completed`, and handles unreadable journals without crashing the wait loop.
