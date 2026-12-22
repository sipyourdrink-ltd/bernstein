# Bernstein - Governance Layer for AI Agents in VS Code

VS Code extension for monitoring and controlling [Bernstein](https://github.com/sipyourdrink-ltd/bernstein), an open-source governance layer for AI agents that runs them in parallel, one git worktree per task. Gives you real-time visibility into tasks, agents, and costs without leaving your editor.

## Features

- **Sidebar views** - dedicated activity bar panel with Agents, Tasks, and Overview views
- **Agent tree with delegation hierarchy** - see active agents, their roles, models, and parent/child relationships
- **Flat task list** - one row per task, not grouped by status; the icon at the start of each row indicates its status (hover for the exact status), and contextual actions depend on that status
- **Dashboard webview** - at-a-glance stats: task breakdown, agent count, cost totals, alerts
- **SSE real-time updates** - live streaming from the orchestrator, no manual refresh needed
- **`@bernstein` chat participant** - query orchestrator status and costs from VS Code Chat
- **Cost tracking** - per-agent and per-model spend, budget warnings when thresholds are exceeded
- **Status bar** - persistent summary of agents, task progress, and total cost

## Commands

| Command | Description |
|---|---|
| `Bernstein: Start` | Launch the orchestrator in a terminal |
| `Bernstein: Refresh` | Force-refresh all tree views |
| `Bernstein: Show Dashboard` | Open the dashboard in a browser |
| `Bernstein: Kill Agent` | Terminate a running agent (context menu) |
| `Bernstein: Show Agent Output` | View an agent's execution logs (context menu) |
| `Bernstein: Cancel Task` | Cancel an open or in-progress task (context menu) |
| `Bernstein: Prioritize Task` | Move a task to the top of the queue (context menu) |
| `Bernstein: Open Task Output` | Open output for a task's assigned agent |
| `Bernstein: Inspect Agent` | Show agent details: role, model, runtime, cost, tasks |
| `Bernstein: Approve Task` | Approve a task pending approval (inline action and context menu) |
| `Bernstein: Reject Task` | Reject a task pending approval (inline action and context menu) |

## Configuration

| Setting | Type | Default | Description |
|---|---|---|---|
| `bernstein.apiUrl` | string | `http://127.0.0.1:8052` | Bernstein API URL |
| `bernstein.apiToken` | string | `""` | Bearer token for API authentication (optional) |
| `bernstein.refreshInterval` | number | `5` | Tree view polling interval in seconds |

Budget notices follow the server's `live_costs.should_warn` and
`live_costs.should_stop` flags: the extension shows a warning or an error
message respectively. Each notice appears once while its condition remains
active and can appear again after the flag clears and becomes active again.

## Requirements

- VS Code 1.100+ per the manifest. Check other editors independently.
- Bernstein running locally - install from [github.com/sipyourdrink-ltd/bernstein](https://github.com/sipyourdrink-ltd/bernstein)

## Quick Start

Install from [Visual Studio Marketplace](https://marketplace.visualstudio.com/items?itemName=alex-chernysh.bernstein)
or [Open VSX](https://open-vsx.org/extension/alex-chernysh/bernstein).
To install the tested Marketplace version from a terminal, run

```sh
code --install-extension alex-chernysh.bernstein@0.2.1
code --list-extensions --show-versions
```

Open the Bernstein sidebar with an approved coordinator already running.
Use **Bernstein: Refresh** to read its dashboard. For evaluation, use an
isolated profile, synthetic data and a coordinator that rejects writes.
The extension can start a terminal and issue task and agent commands.
Leave these controls unused unless separately authorized.

## Privacy

The extension connects to `bernstein.apiUrl` (default `http://127.0.0.1:8052`).
The configured server receives requests and any configured bearer token.
Check the destination before use. Keep tokens out of shared settings.
Task details, costs and agent output may appear in the editor.

Run `code --uninstall-extension alex-chernysh.bernstein` and restart.
Remove any `bernstein.*` settings you added for testing. Uninstalling the
extension does not stop an orchestrator or remove its records.

## License

The manifest declares Apache-2.0 and the bundled LICENSE contains MIT
terms. Maintainer clarification is pending before the next distribution.
