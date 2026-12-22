# Verify Bernstein in an agent host

Use the existing package. Its root `plugin.json`, `mcp.json` and
`skills/bernstein-run/` already implement the portable discovery layout.
This page tracks the consumer checks in
[#8367](https://github.com/sipyourdrink-ltd/bernstein/issues/8367), separately
from Bernstein passing MCP configuration to its own workers.

See the [distribution inventory and portable build steps](distribution.md) for package sources and host routes.

## Choose the interface

| Interface | What it provides | What it requires |
| --- | --- | --- |
| Root Agent Plugins package | The existing skill and local `bernstein mcp` stdio bridge | A client that loads those components and an installed `bernstein` executable on its PATH |
| Existing hosted endpoint, `https://mcp.bernstein.run/mcp` | Read-only receipt interpretation, verification and release-data queries | The host's normal remote MCP connector path; no account or key is advertised by the service |
| An already permitted local CLI | Run, status and verification commands | An existing local execution grant, workspace and provider policy |

The root bridge declaration has no `cwd`. Agent Plugins 1.0 specifies the
plugin root as the default in this case. Record the workspace the host
actually chooses to verify that behavior in the installed client. The hosted
endpoint is the separate
[bernstein-mcp project](https://github.com/sipyourdrink-ltd/bernstein-mcp);
installing its connector does not enable local delegation.

The [Agent Plugins specification](https://agent-plugins.org/specification)
defines package discovery. Its
[client directory](https://agent-plugins.org/compatible-clients) lists
component and transport support, which clients can adopt incrementally.
Directory membership is not a Bernstein installation receipt.

## Read-only acceptance first

1. Record the exact package revision, package version, client version,
   platform, account entitlement, installed components and permission scope.
   Use an isolated test profile when the client supports one. Preserve any
   existing installation and configuration.
2. Install through that client's documented plugin or connector route.
   Confirm the skill and MCP server separately. A copied directory or
   `plugins inspect` result alone does not establish server startup.
3. From the actual client, discover tools and make a bounded read. With the
   local bridge, call `bernstein_status`; for a supplied existing run ID,
   call `bernstein_run_status`. With the hosted service, call `server_info`
   and verify an approved public example receipt.
4. Capture the actual request and response, tool name, input digest,
   timestamp, server version and result. Remove secrets and unrelated data
   before publishing evidence. Record a coordinator error even when the
   bridge returns `live: true`.
5. Remove only the test installation through the same host. Confirm the
   test plugin/connector is absent and the prior configuration still works.

Missing entitlement, unsupported transport and inability to install are
separate outcomes. Preserve the reason and the last completed step. Do not
switch accounts, alter access rules or add a general shell tool to complete
the check. A successful SDK transport call is useful protocol evidence;
it does not establish a native assistant installation or its removal.

`BERNSTEIN_MCP_TOOL_TIER=core` is a tool-catalogue size choice. It includes
`bernstein_run` and is not a read-only permission boundary. A setup check
should invoke only the declared read tools and preserve the existing host
approval policy.

## A separately approved workflow

After the read-only check, reuse an existing approval only if it covers the
exact inputs, workspace, output, permitted tools and budget of the test.
Record that approval and use the configured gates. `bernstein_approve`
signs off an eligible result; it does not grant blanket permission to submit
new runs. An empty administrative run container is not delegated work.

| Workload | Bounded example | Completion evidence |
| --- | --- | --- |
| Code | A small change on a working branch | Accepted diff, relevant checks and the run receipt |
| Report | A report from an approved synthetic dataset | Input digest, cited observations, output artifact and acceptance result |
| Operations | A comparison of supplied service snapshots | Exact snapshot versions, reproducible differences and reviewed conclusions |

These examples do not require live production changes. A generated file,
queued task or session identifier alone does not prove completion. Inspect
the deliverable and acceptance result, then interpret the receipt within
its recorded scope. Embedded-key signature checks establish internal
consistency, not independent producer identity; HMAC checks need the
corresponding trusted key. Keep missing evidence explicit.

See the [16 December native checks](host-evidence.md) for subsequent Codex and VS Code results.

## Evidence at the inspected revision

The following observations refer to core source
`91700f085f23008c59b14ca63c1f6c3377281ab3`, inspected on 14 December 2026.
They do not describe a later release or a deployment.

| Layer | Observed | Still unverified |
| --- | --- | --- |
| Root package | Existing manifests advertise `4.0.4`; stdio argv is `bernstein mcp` | Native install, component loading and removal in a named assistant |
| Local bridge protocol | MCP SDK 2.3.0 negotiated protocol `2025-11-25`; actual status and repeated run-status calls succeeded using a GET-only synthetic coordinator and the committed public journal fixture | A real coordinator, native assistant installation and producer trust |
| Repeated run handle | The public-fixture projection repeated receipt hash `1f3dc622fd760d6ec9dfd6699570daa7f8ee77c3502606bf6a71c40990f4dd44` without changing fixture files | Cryptographic verification of a producer or a new executed workflow |
| Hosted package source | Separate project `62dadb2ac8c54a0e0f46e7000f812b7eaf8f742b` declares package `0.3.0` | Deployed commit and native hosted-assistant acceptance |
| Hosted release data | The service page advertises bundled Bernstein data `v3.19.2` | This value is not the service package version or its rollout SHA |
| Hosted protocol | SDK initialize, tool discovery, `server_info` and `verify_receipt` completed against the public endpoint. The committed `golden-short` vector returned `valid`, matching its expected receipt identity and checks | Native assistant installation, independent verification of the server's signed verdict and deployed source SHA |
| Delegated example | The skill describes the separate approval and evidence steps | No new delegated workflow is claimed by this inspection |

The hosted vector returned receipt identity
`3c34a53c46f3d6f3f4b79be679537e864ed8effec655f5cacc78494780a6e70d`.
Its embedded-key signature check was `ok`; audit HMAC remained
`unverifiable` without the producing installation's key, as the public
fixture expects. An erroneous final harness assertion compared this
identity with raw request bytes. Offline comparison of the retained
responses with the committed canonical vector established the match;
the failed assertion was preserved and no network retry was needed.

The existing `test_repo_root_mcp_bridge.py` covers the declared command's
initialization handshake. `skills package conformance` exercises skill
installation directories and self-check commands. Neither starts each
named assistant or proves its MCP tool invocation. Coverage of untested
clients is **unknown**, not zero and not a count of adapter aliases.

## Personal and hosted clients

Documentation was checked on 14 December 2026. Entitlement and execution
must be established in the selected account before a client row can pass.

| Client | Documented route | Bernstein-specific limit |
| --- | --- | --- |
| Claude Duet | [Account plugins, skills and connectors](https://support.claude.com/en/articles/17631495-get-started-with-claude-duet) | Plan, billed country and organization availability matter. This inspection did not run Claude or establish account entitlement. A local stdio declaration does not itself establish a cloud connector. |
| Hermes | [Portable Agent Plugins](https://hermesagent.com/docs/developer-guide/plugins) | The runtime needs the declared executable. Loading the manifest and completing a tool call are separate checks. |
| OpenClaw | [Plugin bundles](https://docs.openclaw.ai/plugins/bundles) | Inspection can identify a bundle without proving server startup or tool execution. |
| Perplexity Computer | [Custom plugin upload or GitHub import](https://www.perplexity.ai/help-center/en/articles/2026100802-create-or-upload-a-custom-plugin) | Local stdio entries are skipped. Use the existing remote verifier through the normal connector path for read-only work; it does not provide delegated operations. |
| Other clients in the directory | The client's linked official setup instructions | Verify components, transport, entitlement and actual calls individually. No blanket compatibility claim follows from the listing. |

## Bernstein as the host

Keep the inverse path separate:

| Step | Existing implementation | Evidence boundary at the inspected revision |
| --- | --- | --- |
| Plugin return to registry | `PluginManager.collect_plugin_mcp_servers` and `MCPRegistry.register_plugin_servers` | Unit tests call collection directly; no ordinary orchestrator call site was found |
| Registry to spawner | `resolve_for_tasks` and `build_mcp_config_for_task` | Existing tests pass the merged config to a mocked adapter |
| Codex adapter | `CodexAdapter.spawn(..., mcp_config=...)` | Argument accepted but not consumed; no task-supplied delivery proved |
| Gemini adapter | `GeminiAdapter.spawn(..., mcp_config=...)` | Argument accepted but not consumed; no task-supplied delivery proved |
| Pi adapter | `PiAdapter.spawn(..., mcp_config=...)` | Config ignored and native extension discovery disabled; no delivery proved |
| Native tool invocation | A request and response from the exact selected adapter/client | Required before claiming coverage for that adapter |

See [MCP server injection](mcp-server-injection.md) for the collection
contract. HTTP catalog support remains assigned work in
[#6456](https://github.com/sipyourdrink-ltd/bernstein/issues/6456) and
[#7663](https://github.com/sipyourdrink-ltd/bernstein/pull/7663).
Agent Plugins skill import from #4448 and MCP config import from #3849
are already present; import is not proof of the final call.
Using Hireex through Bernstein is optional and does not block Hireex's
direct plugin or MCP path.
