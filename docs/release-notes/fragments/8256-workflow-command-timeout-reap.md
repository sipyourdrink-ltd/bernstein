## Reap owned process trees and drain pipes on workflow command timeouts

`WorkflowRunner._execute_command` now launches command-typed workflow nodes in an isolated POSIX process group or supervised Windows Job Object and reaps the full owned process tree on timeout or `KeyboardInterrupt`, including across parallel workflow layers (issue #8256).

- Drains `stdout` and `stderr` with non-blocking cancellable readers (4 MiB per-stream cap) and awaits pipe EOF before reaping the leader process so POSIX `pgid` identity stays kernel-pinned across the full timeout window while closing read descriptors without leaking threads on timeout.
- Delivers `SIGTERM` before polling `proc.poll()`, escalates to `SIGKILL` on POSIX or `TerminateJobObject` on assigned Windows Job Objects, and confirms termination via `ESRCH` or `QueryInformationJobObject` (`ActiveProcesses == 0`) plus observed pipe closure.
- Validates `cleanup_confirmed` and `reap_receipt` fail-closed across `.node.json` and `.loop.json` checkpoints, emits timeout and interrupt reap audit events, skips downstream `always_run` nodes, and refuses `bernstein workflow resume` whenever cleanup could not be confirmed.
