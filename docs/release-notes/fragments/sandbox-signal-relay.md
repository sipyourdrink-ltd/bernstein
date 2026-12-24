## Agents in a Docker sandbox receive their signals

With `--sandbox docker` each agent works in a clone inside its container, so
the `WAKEUP` and `SHUTDOWN` files written under the run's checkout never
reached it and it was stopped without a chance to commit. Those two files are
now copied into the agent's own sandbox while it runs. No new directory is
mounted. A signal that is withdrawn becomes an empty file there, and agents
are now told to act on a signal file only when it has content. Agents in
containers started through the Podman or Docker command line, and agents
behind a runtime bridge, are not changed by this.

What an agent has committed to a branch in its Docker sandbox is fetched into
`refs/remotes/sandbox/<session>/` when it exits, and now also when Bernstein
stops it. The fetch is best effort. If it is already running when the agent is
stopped, it is allowed to finish; otherwise the stop waits for it at most three
seconds and then removes the container anyway. Changes that were never
committed are lost with the container, and so are the commits of an agent that
runs into its own time limit. Containers still left when the run itself ends
are removed without waiting for a fetch.
