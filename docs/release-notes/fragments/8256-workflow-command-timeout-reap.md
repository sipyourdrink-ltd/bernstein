## Reap owned process trees and drain pipes on workflow command timeouts

`WorkflowRunner._execute_command` now launches command-typed workflow nodes in an isolated POSIX process group or Windows Job Object and reaps the full owned process tree on timeout or `KeyboardInterrupt` (issue #8256).

- Drains `stdout` and `stderr` with unbuffered bounded readers so grandchildren inheriting open descriptors cannot stall timeout handling while still preserving partial output emitted before the deadline.
- Polls `proc.poll()` during graceful `SIGTERM` and force-kill confirmation so zombie session leaders do not mask group exit, escalating to `SIGKILL` / `TerminateJobObject` when descendants ignore `SIGTERM`.
- Records `cleanup_confirmed` and `reap_receipt` on `NodeExecution`, persisted node checkpoints, and workflow audit events, skipping downstream `always_run` nodes and refusing `bernstein workflow resume` when process cleanup could not be confirmed.
