# Integration distribution inventory

Snapshot on 2026-12-16 at `c274c5a27` for [#8375](https://github.com/sipyourdrink-ltd/bernstein/issues/8375).
Versions below identify source artifacts. No store publication, publisher
authorization or independent installation is inferred. Packaging and
submission owners remain unassigned. Author and publisher fields identify
metadata only.

## Build and inspect the portable package

Run from a clean checkout with a fresh output path.

```sh
uv run python scripts/gen_distribution_manifests.py --check --portable-zip bernstein-4.0.4.zip
uv run python -m zipfile -l bernstein-4.0.4.zip
uv run python -m zipfile -e bernstein-4.0.4.zip bernstein-review
```

The build validates the generated manifests against the vendored Agent
Plugins 1.0.0 schemas, checks release metadata and packages only the license,
two root manifests, skill and worked examples. The ZIP is a transport
artifact. Use the extracted directory with a compatible loader. Review the
skill before enabling it. The bridge starts the local `bernstein mcp`
executable from PATH and does not enforce a read-only sandbox. Leave it
disabled unless the client can restrict execution and tools appropriately.

For an update, extract into a new directory and retain the previous version
until verification succeeds. Disconnect the bridge and remove the host's
registration before deleting only the extracted copy. Check that tools
disappear after restart and unrelated settings survive. Follow the
[existing #8367 procedure and versioned results](agent-plugin-verification.md)
for synthetic status and receipt checks, approval boundaries and evidence.
A successful archive test supplies no native client evidence.

## Sources and overlap

| Artifact | Maintained source and declared identity | Scope and evidence |
| --- | --- | --- |
| Portable package | [Plugin metadata](https://github.com/sipyourdrink-ltd/bernstein/blob/main/.plugin/plugin.json) and [bridge](https://github.com/sipyourdrink-ltd/bernstein/blob/main/.mcp.json), chernistry, bernstein 4.0.4 | Generate root plugin.json and mcp.json together. The older command, rule and agent directories are outside the portable bundle. |
| Skill | [bernstein-run](https://github.com/sipyourdrink-ltd/bernstein/blob/main/skills/bernstein-run/SKILL.md), bundled with 4.0.4 | Instructions for inspection and approved delegation. Separate from internal role templates. |
| MCP registry | [server.json](https://github.com/sipyourdrink-ltd/bernstein/blob/main/server.json), io.github.sipyourdrink-ltd/bernstein 4.0.4 | Registry metadata, separate from the hosted read-only service. |
| VS Code | [package.json](https://github.com/sipyourdrink-ltd/bernstein/blob/main/packages/vscode/package.json), alex-chernysh.bernstein 0.2.1 | Monitoring and task controls. [Publication instructions](https://github.com/sipyourdrink-ltd/bernstein/blob/main/packages/vscode/PUBLISH.md) require a separate release. |
| Cursor | [Cursor manifest](https://github.com/sipyourdrink-ltd/bernstein/blob/main/packages/cursor-plugin/.cursor-plugin/plugin.json), Alex Chernysh, bernstein 0.1.0 | Eight separate skills include task creation and approval. Do not silently replace these with the portable skill. |
| Outbound adapters | [Registry](https://github.com/sipyourdrink-ltd/bernstein/blob/main/src/bernstein/adapters/registry.py) | Bernstein launches workers. An adapter name supplies no inbound host evidence. |

## Host routes to verify

See [native checks and exact versions](host-evidence.md) for VS Code and Codex. Other rows are candidates for testing.
For remote MCP use only the separate hosted endpoint documented in #8367.
For local stdio review the generated mcp.json and use the host's own
configuration format. Never grant general shell access for the smoke test.

| Host and primary documentation | Candidate route and remaining boundary |
| --- | --- |
| [VS Code](https://code.visualstudio.com/docs/configure/extensions/extension-marketplace) | Build 0.2.1 with `npm ci` then `npm run package` in packages/vscode. Both [Marketplace](https://marketplace.visualstudio.com/items?itemName=alex-chernysh.bernstein) and [Open VSX](https://open-vsx.org/extension/alex-chernysh/bernstein) installed in clean VS Code 1.150.0 profiles. License review pending. |
| [JetBrains AI Assistant](https://www.jetbrains.com/help/ai-assistant/acp.html) | [ACP registration](https://github.com/sipyourdrink-ltd/bernstein/blob/main/packaging/acp-registry/bernstein/agent.json) is an external agent route. No native plugin ZIP or plugin.xml identified for [JetBrains Marketplace submission](https://plugins.jetbrains.com/docs/marketplace/uploading-a-new-plugin.html). |
| [Cursor](https://cursor.com/docs/plugins) | [Local plugin instructions](https://github.com/sipyourdrink-ltd/bernstein/blob/main/packages/cursor-plugin/README.md) for 0.1.0. Store status and [publisher eligibility](https://cursor.com/marketplace-publisher-terms) unknown. |
| [Windsurf](https://docs.windsurf.com/windsurf/cascade/mcp), [Gemini CLI](https://geminicli.com/docs/tools/mcp-server/), [Antigravity](https://antigravity.google/docs/mcp/) | Test MCP configuration per client. No shared plugin loader assumed. |
| [Claude](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp), [Claude Code](https://code.claude.com/docs/en/plugins) | Remote connector for Claude. Check Claude Code plugin layout separately before advertising a native install. |
| [ChatGPT](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt), [Codex](https://developers.openai.com/codex/skills/) | Check workspace permission for remote MCP. Codex CLI 0.178.0 discovered the skill and called both MCP endpoints separately. Work distribution eligibility unresolved. |
| [Kimi Code CLI](https://www.kimi-cli.com/), [GLM](https://docs.z.ai/guides/capabilities/mcp-call) | Confirm the exact client. Model API tool support does not establish a consumer plugin route. |
| [Perplexity](https://www.perplexity.ai/en-GB/changelog/what-we-shipped---march-13-2026), [Grok](https://docs.x.ai/) | Consumer setup and eligibility unresolved. Use synthetic examples as text only until verified. |

## Release tracking

Track the next [Marketplace update](https://github.com/sipyourdrink-ltd/bernstein/issues/8377)
and [Open VSX update](https://github.com/sipyourdrink-ltd/bernstein/issues/8378)
separately. Both await license clarification.

For each store record the named maintainer, approved listing and permission
disclosure, package digest, submission, acceptance, public URL and independent
clean install separately. Keep rollback and removal results with the exact
host version. Do not submit on the strength of this inventory.
