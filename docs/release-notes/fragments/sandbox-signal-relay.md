## Agents in containers receive their signals

With `--sandbox docker` each agent works in a clone inside its container, so
the `WAKEUP` and `SHUTDOWN` files written under the run's checkout never
reached it and it was stopped without a chance to commit. Those two files are
now copied into the agent's own sandbox while it runs; no directory is mounted
for this. A signal that is withdrawn becomes an empty file there, and agents
are now told to act on a signal file only when it has content.

Containers started through the Podman or Docker command line (`--sandbox
podman`, a `sandbox` section used without `--sandbox`, or `--container`) had
the same gap. Each now mounts its own session's signal directory, read-only, so
signals are visible as they are written. Other sessions' directories are not
added. Nothing is mounted, and a warning is logged, when the worktree's signal
folder is a link to a place outside it, for example because `.sdd` is listed in
`symlink_dirs`. An agent cannot delete a file there. The default mounts still do not
include the repository's git directory, so this does not by itself let an agent
in such a container commit; its files stay in the worktree on the host when the
container is removed. Agents behind a runtime bridge are not changed.

What an agent has committed to a branch in its Docker sandbox is fetched into
`refs/remotes/sandbox/<session>/` when it exits, and now also when Bernstein
stops it. The fetch is best effort. If it is already running when the agent is
stopped, it is allowed to finish; otherwise the stop waits for it at most three
seconds and then removes the container anyway. The sandbox's exec time limit
for an agent used to be 30 minutes, whatever runtime the run allowed it. In a
single-cell run with the default sandbox settings it now falls after that
runtime, so Bernstein's own timeout stops the agent first. Multi-cell runs
have no such timeout and keep the 30 minute limit. An agent whose task is
complete but which has not exited 30 seconds later is now stopped, after its
commits are fetched. When an agent does run into the
sandbox's exec time limit, its container is killed, then started again for the
fetch, and removed afterwards; the agent's exec is not started again. Changes
that were never committed are lost with the container. Containers still left
when the run itself ends are removed without waiting for a fetch.
