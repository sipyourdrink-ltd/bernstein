## Spawned agents authenticate with their own token

A spawned agent now finds its task-scoped token in `BERNSTEIN_AGENT_TOKEN`,
and `bernstein task complete` and the MCP bridge present that token first. It
is revoked when the agent ends during a run. `BERNSTEIN_AUTH_TOKEN` stays with
the processes the operator runs and is no longer passed to agents. An agent's
own token does not let it approve work or change the tasks of others. The
bulletin board and the direct channel (`/bulletin`, `/channel`) refuse an agent
token, as before.
Without `BERNSTEIN_HOOK_SECRET`, agents sign hook events with a secret derived
from the operator token.

**Upgrading:** a script that read `BERNSTEIN_AUTH_TOKEN` inside an agent should
read `BERNSTEIN_AGENT_TOKEN`. A custom adapter should build the environment
with `build_filtered_env`: one that passes its own environment on whole still
hands the operator token over. An agent started outside a task, for example by
`bernstein compare`, gets no token.

In a cluster, upgrade the central server before the workers: an older one
refuses the hook events of their agents. On a worker, `BERNSTEIN_AGENT_TOKEN`
holds the worker's token, which is not limited to a task, unless you start the
worker with `--withhold-agent-token`.
