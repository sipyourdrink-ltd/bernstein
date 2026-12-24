## Agents in a Docker sandbox receive their signals

With `--sandbox docker` each agent works in a clone inside its container, so
the `WAKEUP` and `SHUTDOWN` files written under the run's checkout never
reached it and it was stopped without a chance to commit. Those two files are
now copied into the agent's own sandbox while it runs. No new directory is
mounted. Agents in containers started through the Podman or Docker command
line, and agents behind a runtime bridge, are not changed by this.
