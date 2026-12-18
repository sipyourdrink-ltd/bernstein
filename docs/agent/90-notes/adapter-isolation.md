# Adapter & Spawner Isolation Architecture

`CLIAdapter.spawn` takes a prompt, working directory, model configuration and
session ID and returns a `SpawnResult` (`src/bernstein/adapters/base.py:878`).

## Isolation Principles

- **Worktree selection.** `worktree_manager_for_repo` returns `None` when
  worktrees are disabled. Otherwise it reuses or creates a manager for the
  resolved repository root (`src/bernstein/core/agents/spawner_worktree.py:95`).
- **Scope.** A worktree separates relative writes between sessions.
  A working directory alone cannot guarantee host isolation
  (`src/bernstein/core/agents/spawner_core.py:476`).
- **Startup.** `CLIAdapter._probe_fast_exit` treats an early nonzero exit as a
  spawn failure (`src/bernstein/adapters/base.py:1050`). It distinguishes
  `RateLimitError` and `StandingCapError` from other early exits that raise
  `SpawnError` (`src/bernstein/adapters/base.py:1059`).
