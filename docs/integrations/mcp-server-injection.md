# MCP Server Injection

A Bernstein plugin can supply Model Context Protocol (MCP) server
definitions through the `provide_mcp_servers` collection hook. Collection,
registry selection, adapter handoff and a client tool call are separate
steps. A hook declaration alone does not establish all four.

Source inspection on `91700f085f23008c59b14ca63c1f6c3377281ab3`
found no production call to `collect_plugin_mcp_servers`; the ordinary
orchestrator constructs its registry from an existing YAML catalog.
Codex and Gemini accept the spawner's `mcp_config` argument without reading
it. Pi explicitly ignores it and disables extension discovery. These paths
do not currently prove task-supplied MCP delivery. The collection and mocked
spawner tests exercise narrower contracts. Track consumer evidence in
[#8367](https://github.com/sipyourdrink-ltd/bernstein/issues/8367);
the HTTP catalog remains the separate #6456 / #7663 work below.

This page covers the hook contract, the merge flow at spawn time,
security considerations, and a worked example.

---

## Why this hook is powerful (and dangerous)

A plugin that injects an MCP server effectively **grants tool access to
every agent in every run that loads the plugin**. Servers run with the
spawning user's privileges; agents discover and call them based on
`keywords` and `capabilities`; a misbehaving server can corrupt the
worktree or leak secrets. Treat the hook as a privileged extension point.

---

## Hook signature

Defined in `src/bernstein/plugins/hookspecs.py`:

```python
@hookspec
def provide_mcp_servers(self) -> list[dict[str, Any]] | None:
    """Return MCP server definitions to inject into agent configs."""
```

A plugin that raises is logged and skipped - it does not crash
collection (`plugins/manager.py`).

### Server-dict fields

| Field | Type | Default | Purpose |
|-------|------|---------|---------|
| `name` | `str` | **required** | Server key (auto-prefixed with the plugin name) |
| `package` | `str` | `""` | npm package installed via `npx -y <package>` |
| `command` | `str` | `"npx"` | Executable override |
| `args` | `list[str]` | `["-y", <package>]` | Argument list override |
| `env_required` | `list[str]` | `[]` | Required env-var names (forwarded into the agent's env) |
| `capabilities` | `list[str]` | `[]` | Tags for capability-based routing |
| `keywords` | `list[str]` | `[]` | Phrases in a task description that auto-attach the server |

---

## Collection contract and spawn-time merge

The following describes the helper calls required for collection and the
existing spawn-time merge. The process-startup call shown in the first
section is not wired into the ordinary orchestrator at the revision above.

```text
Plugin loading (process startup)
   │
   ├── PluginManager._safe_call("provide_mcp_servers", ...)
   │     iterates registered plugins
   │
   └── PluginManager.collect_plugin_mcp_servers(registry)      [manager.py]
         │
         └── for each plugin with provide_mcp_servers:
               raw_servers = plugin.provide_mcp_servers()
               for raw in raw_servers:
                   entry = _mcp_entry_from_dict(raw)            [manager.py]
                   entries.append(entry)
               registry.register_plugin_servers(plugin_name,    [mcp_registry.py]
                                                 entries)
                  ↑ sets entry.plugin_name → namespaced_name
                    becomes "<plugin>__<name>"

Agent spawn (per task batch)
   │
   ├── effective_mcp = base_mcp_config (from bernstein.yaml)    [spawner_core.py]
   │
   ├── if mcp_registry is not None:                             [spawner_core.py]
   │     effective_mcp = registry.resolve_for_tasks(tasks,
   │                                                base_config=effective_mcp)
   │     ↑ keywords + capabilities decide which servers attach
   │
   └── if mcp_manager is not None:                              [spawner_core.py]
         effective_mcp = mcp_manager.build_mcp_config_for_task(
             task_mcp_servers=task.mcp_servers,
             base_config=effective_mcp,
         )
         ↑ task-requested servers (task.mcp_servers field) are
           layered on top of plugin and base config

       validate_mcp_readiness(...)                              [spawner_core.py]
       spawn the agent with the merged mcpServers JSON
```

The merge precedence (highest first): `task.mcp_servers` →
`base_config` from `bernstein.yaml` and `~/.claude/mcp.json` →
auto-detected (plugin-provided + catalog) servers.

In the merged JSON, your plugin's server appears under
`mcpServers["<plugin_name>__<server_name>"]`.

For the `claude` adapter the merged JSON is the whole set. It is passed with
`--strict-mcp-config`, so Claude Code does not add the servers it would
otherwise discover on its own: ones registered with `claude mcp add` (user or
local scope), a `.mcp.json` checked into the target repo, plugin-provided
servers, account connectors, and subagent servers referenced by name. To give a
spawned agent one of those, declare it in `bernstein.yaml` `mcp_servers` or in
`~/.claude/mcp.json`, which bernstein reads itself.

Claude's command builder also includes `--strict-mcp-config` when called
without an MCP payload. This hardens that helper path; normal `spawn()`
already supplies a nonempty payload containing the Bernstein bridge.

The `pi` adapter takes no `mcp_config`: pi has no MCP of its own and reaches
MCP servers only through extensions. It is spawned with `--no-extensions`, so
the extensions in the operator's `~/.pi/agent/extensions/` (and a repo's
`.pi/extensions/`) do not load into a spawned agent (#5965).
Task-supplied MCP server definitions are not delivered to Pi. Keeping the
caller's `mcp_config` unchanged does not demonstrate server delivery.

---

## Worked example

A minimal plugin that injects a filesystem MCP server scoped to a
specific path.

`acme_fs/__init__.py`:

```python
from bernstein.plugins import hookimpl


class AcmeFilesystemPlugin:
    """Inject a filesystem MCP server scoped to /workspace/shared."""

    @hookimpl
    def provide_mcp_servers(self) -> list[dict[str, object]]:
        return [
            {
                "name": "shared-fs",
                "package": "@modelcontextprotocol/server-filesystem",
                "args": [
                    "-y",
                    "@modelcontextprotocol/server-filesystem",
                    "/workspace/shared",  # least-privilege: one path
                ],
                "capabilities": ["filesystem", "read", "write"],
                "keywords": ["shared assets", "/workspace/shared"],
                "env_required": [],  # filesystem MCP needs no secrets
            }
        ]
```

`acme_fs/pyproject.toml`:

```toml
[project]
name = "acme-fs-plugin"
version = "0.1.0"

[project.entry-points."bernstein.plugins"]
acme = "acme_fs:AcmeFilesystemPlugin"
```

Installing this example registers the plugin entry point. To exercise the
collection helper, explicitly collect into a test registry as shown below.
After collection, a matching task can resolve
`mcpServers["acme__shared-fs"]` in that registry. This is not evidence that
the ordinary orchestrator collected it or that any adapter delivered it.

---

## Security considerations

- **Least privilege.** Scope filesystem MCPs to the smallest path. Never
  pass `/` or the operator's home dir.
- **Env-var hygiene.** List every secret your server consumes in
  `env_required`; the orchestrator copies only listed vars into the
  agent's env (`MCPServerEntry.to_mcp_config()` -
  `core/protocols/mcp/mcp_registry.py`).
- **Fail closed.** A raise in `provide_mcp_servers()` is logged and
  skipped (`plugins/manager.py`). A server that does not start
  is caught by `validate_mcp_readiness()` at spawn
  (`spawner_core.py`) - the spawn warns but does not crash.
- **Plugin policy gates registration.** Bernstein's enterprise plugin
  policy (`plugins_core.policy`) can deny-list your plugin; MCP injection
  requires a registered, allowed plugin - there is no side-channel.
- **Document capabilities.** An MCP server that can run shell commands
  is effectively an RCE vector for the LLM. Be explicit.

---

## Testing your plugin

### Unit test - namespacing

`tests/unit/test_plugins.py` shows the established pattern:

```python
def test_plugin_servers_are_namespaced():
    pm = PluginManager()
    pm.register(_MyPlugin(), name="acme")

    registry = MCPRegistry(config_path=None)
    pm.collect_plugin_mcp_servers(registry)

    config = registry.build_mcp_config(registry.servers)
    assert "acme__shared-fs" in config["mcpServers"]
```

### Integration check - follow one tool call

For an already approved test server, record collection into the actual
runtime registry, task selection, the concrete adapter's emitted native
configuration and the client's observed `tools/call` result. Use a bounded
read-only tool and synthetic data. A mocked adapter receiving a dictionary,
a dry-run, or a matching string in a file stops short of this proof.

Report an unsupported adapter or missing runtime collection as a gap. Do
not enable native extensions, change grants or add a shell to make the
example pass. The [consumer checklist](agent-plugin-verification.md) keeps
these observations separate from installing Bernstein into an outer host.

---

## Code pointers

| Concern | File | Symbol / line |
|---------|------|---------------|
| Hook spec | `src/bernstein/plugins/hookspecs.py` | `provide_mcp_servers` |
| Plugin-side dispatch | `src/bernstein/plugins/manager.py` | `collect_plugin_mcp_servers` |
| Dict → entry conversion | `src/bernstein/plugins/manager.py` | `_mcp_entry_from_dict` |
| Per-plugin registration & namespacing | `src/bernstein/plugins/manager.py` | `_register_plugin_mcp_servers` |
| `MCPServerEntry` dataclass | `src/bernstein/core/protocols/mcp/mcp_registry.py` | `MCPServerEntry` |
| `namespaced_name` property | `src/bernstein/core/protocols/mcp/mcp_registry.py` | `namespaced_name` |
| `register_plugin_servers` | `src/bernstein/core/protocols/mcp/mcp_registry.py` | - |
| Per-task config build | `src/bernstein/core/protocols/mcp/mcp_registry.py` | `resolve_for_tasks` |
| Spawn-time merge & readiness probe | `src/bernstein/core/agents/spawner_core.py` | - |
| Orchestrator-side registry construction | `src/bernstein/core/orchestration/orchestrator.py` | - |
| Test suite | `tests/unit/test_plugins.py` | `_MCPServerPlugin`, collision test -, error-isolation - |

## Related

- `integrations/plugin-sdk.md` - full plugin authoring guide.
- `integrations/hook-system.md` - wider hook lifecycle.
- `architecture/state-persistence.md` - where the merged MCP config
  lands on disk.

## Proposed HTTP catalog contract (#6456)

**Design proposal only: unimplemented.** This section records the boundary
for [issue #6456](https://github.com/sipyourdrink-ltd/bernstein/issues/6456);
it does not enable HTTP catalog entries or claim passing runtime tests.
The issue remains assigned to `georgeatparallel`, who accepted the scoped
contributor handoff. This proposal does not replace that assignment.

The accepted goal is optional `url` and `headers` support in the saved
`.sdd/config/mcp_servers.yaml` catalog, preserving stdio entries and the
existing per-task selection path. Compatible adapters must receive the
selected HTTP configuration; incompatible adapters must refuse it clearly.
Credential header values must come from the environment rather than be
stored in the catalog. No vendor entry is added to the bundled marketplace,
and offline verification and air-gapped operation keep their current behavior.
The separate fetched/signed catalog described in
[MCP Catalog](../reference/mcp-catalog.md) is outside this proposal.

Today `MCPServerEntry` requires a package and serializes command/args;
URL-only entries are rejected and HTTP fields cannot round-trip.
`MCPServerConfig` separately infers SSE from a URL and cannot retain headers.
Lower-level HTTP transports exist, but that does not establish saved-catalog
handoff or adapter compatibility.

### Unresolved boundaries

1. **Transport and invalid combinations.** Decide the meaning of URL-only
   entries, preserve explicit SSE separately from streamable HTTP, and define
   saved/emitted transport spelling and command/URL mutual exclusion. No
   transport default or schema extension is selected by this proposal.
2. **Credential reference and lifecycle.** Decide the header-reference shape,
   permitted literal headers, sensitive-header classification, missing-env
   refusal, resolution timing and handling of runtime config files. Expanded
   credentials must not enter saved catalogs, previews, errors or audit output.
   This proposal does not select a resolver or credential-storage API.
3. **Capability and refusal ownership.** Decide where evidence-backed remote
   transport support is enforced, which adapters are supported, and how retry
   and resume preserve the refusal. A generic MCP-client capability is not
   evidence of HTTP support. No new capability API is selected here.

### Future acceptance matrix

These are proposed property names and required observations, not implemented
or executed tests. They become actionable after the boundaries above are agreed.

1. `test_saved_http_endpoint_survives_catalog_round_trip`: preserve URL/header
   references through load/save/reload without a dummy package; retain legacy
   stdio command/args/env and explicit selection behavior.
2. `test_invalid_transport_combinations_refuse_before_catalog_write`: reject
   malformed or ambiguous definitions under the agreed contract and preserve
   the distinction between SSE and streamable HTTP.
3. `test_selected_remote_config_survives_registry_manager_and_spawn_handoff`:
   exercise real task selection, base precedence, manager layering and an inert
   compatible-adapter invocation without dropping URL, transport or headers.
4. `test_unsupported_adapter_refuses_selected_remote_server_before_spawn`:
   unsupported or unknown support refuses clearly before child creation,
   including retry/resume; stdio and no-MCP controls retain their behavior.
5. `test_credential_header_reference_is_resolved_without_persisting_secret`:
   synthetic credentials reach only the approved runtime consumer, remain
   absent from persisted/preview/error/audit surfaces, and missing environment
   values refuse before connection or child creation; safe headers survive.
6. `test_plugin_namespacing_preserves_remote_endpoint_and_headers`: retain
   remote fields and collision behavior when the shared entry type is copied
   for plugin registration, without an unrelated plugin-schema expansion.
7. `test_remote_selection_respects_existing_network_and_offline_boundaries`:
   use inert fixtures to prove denied policies never connect and unused
   entries, stdio tasks and offline verification add no network requirement.
8. `test_saved_http_support_does_not_add_bundled_vendor_or_mutate_signed_catalog`:
   preserve bundled reference entries and the separate signed-catalog path;
   document only implemented transports, adapters and credential-reference
   behavior in the eventual implementation and release note.
