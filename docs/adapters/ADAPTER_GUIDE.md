# Adapter Selection Guide

Bernstein ships adapters for the full roster of CLI coding agents in
`src/bernstein/adapters/` (including a `generic` catch-all), along with
support modules (caching, conformance testing, environment isolation,
plugin SDK, etc.). Run `bernstein integrations list` for the current set.

All CLI agent adapters implement the `CLIAdapter` interface (`adapters/base.py`):
`spawn()`, process monitoring via PID, log capture to `.sdd/runtime/<session>.log`,
and timeout watchdog with SIGTERM-then-SIGKILL cleanup.

Source of truth: `src/bernstein/adapters/registry.py`, individual adapter files.

> **Quick pick**: Need the strongest results? → `claude` with `model: opus`.
> Free tier? → `gemini` or `qwen`. Air-gapped? → `ollama`.
> Multi-provider resilience? → combine `claude` + `codex` + `gemini`.

### Dual role: agents AND scheduler

Every adapter can serve two roles in Bernstein:

1. **As an agent** - spawned per-task to write code, run tests, commit changes
2. **As the internal scheduler LLM** - used by the Manager for goal decomposition into tasks, and by the quality gates for automated review (quality gates, review rubric, cross-model verification, janitor cleanup checks)

Set the scheduler model in `bernstein.yaml`:
```yaml
internal_llm_provider: gemini            # any adapter name
internal_llm_model: gemini-pro
```

This means you can run Bernstein with **zero Claude Code dependency** - use `qwen` or `gemini` for everything, or run fully air-gapped with `ollama`.

---

## Comparison Matrix

| Adapter | Provider | Models | Reasoning | Cost Tier | Tool Use | Structured Output | MCP | Recommended Use Case |
|---------|----------|--------|-----------|-----------|----------|-------------------|-----|----------------------|
| `claude` | Anthropic | opus, sonnet, haiku | ★★★★★ (opus) / ★★★★ (sonnet) / ★★ (haiku) | $$–$$$ | Full (role-scoped) | JSON schema enforced | Yes | Primary workhorse - architecture, features, tests, docs |
| `codex` | OpenAI | GPT-5, GPT-5 mini | ★★★★★ (GPT-5) / ★★★★ (mini) | $$–$$$ | Full | JSON (`--json`) | No | Provider diversity; OpenAI reasoning models |
| `openai_agents` | OpenAI (Agents SDK v2) | GPT-5, GPT-5 mini, o4 | ★★★★ | $–$$$ | Full (SDK tool protocol) | JSONL event stream | Yes (Bernstein-bridged) | OpenAI sandboxed execution with E2B / Modal / Docker |
| `gemini` | Google | Gemini Pro, Gemini Flash | ★★★★★ (Pro) / ★★★★ (Flash) | Free–$$$ | Full | JSON (`--output-format json`) | No | Free-tier usage; cost-effective medium tasks |
| `aider` | Multi | Any (Anthropic/OpenAI/Azure) | Inherited from model | $–$$$ | File editing | No | Commit-per-change workflows; focused file edits |
| `amp` | Sourcegraph | Anthropic + OpenAI models | ★★★★★ (opus/o3) | $$–$$$ | Full | No | Sourcegraph-integrated teams; codebase-aware context |
| `qwen` | Multi | qwen3-coder, qwen3.6-plus | ★★★ | Free–$$ | Full | No | Cost-sensitive; low-complexity tasks; free OpenRouter |
| `ollama` | Local | deepseek-r1, qwen2.5-coder, phi4, deepseek-v4-flash, deepseek-v4-pro | ★★★★ (v4-pro) / ★★★ (r1:70b) / ★★ (7b) | Free | File editing (via Aider) | No | Air-gapped; privacy-sensitive; zero API cost; EU-residency profile via DeepSeek V4 - see [deepseek.md](deepseek.md) |
| `cody` | Sourcegraph | Anthropic/OpenAI/Google (via SG) | Inherited from model | $$ | Chat only | No | Sourcegraph-integrated with codebase-level context |
| `cursor` | Cursor | Cursor's model routing | ★★★★ | $$ | Full | No | Teams with Cursor subscriptions |
| `goose` | Block | Anthropic models | ★★★★ | $$–$$$ | Full | No | Teams already using Block's Goose |
| `continue` | Multi | Anthropic/OpenAI/Google | Inherited from model | $–$$$ | Full | No | Teams with existing Continue.dev configurations |
| `opencode` | Multi | Any configured provider | Inherited from model | $–$$$ | Full | JSON (`--format json`) | No | Multi-provider setups; single CLI interface |
| `kiro` | AWS | AWS-managed models | ★★★ | $$ | Full | No | AWS-centric teams using AWS AI services |
| `kilo` | Kilo Code | Any (via provider routing) | Inherited from model | $–$$$ | Full | No | Teams already using Kilo Code |
| `kimchi` | Open-weight / Hosted | Open-weight, Ollama, hosted | ★★★★ | $–$$$ | Full | ACP (`--mode acp`) | No | Open-weight or Ollama-hosted models; unattended runs completing on a commit |
| `iac` | N/A | N/A (Terraform/Pulumi) | N/A | N/A | IaC plan+apply | No | Infrastructure tasks - pair with LLM adapter for codegen |
| `generic` | Any | Pass-through | Depends on CLI | Varies | Depends on CLI | No | Unlisted CLIs; prototyping new adapters |
| `python_runtime` | Any (Python-invoked runtime) | Pass-through to the configured runtime | Depends on runtime | Varies | Depends on runtime | Stream JSON (runner events) | No | Agent runtimes with a Python API and no CLI - configure `runtime_module` + `runtime_entrypoint` |
| `mock` | None | None (simulated) | N/A | Free | Simulated | Simulated | Unit and integration tests only |

**Reasoning key:** ★★★★★ Exceptional (frontier reasoning) · ★★★★ Strong · ★★★ Good · ★★ Basic · ★ Minimal  
**Cost tier key:** Free = no API cost · $ = <$0.01/task · $$ = $0.01–$0.10/task · $$$ = $0.10+/task  
Actual costs depend on task complexity, token usage, and provider pricing.

---

## Detailed Adapter Profiles

### claude (Anthropic Claude Code)

The primary adapter. Deepest integration with Bernstein.

**Install:**
```bash
npm install -g @anthropic-ai/claude-code
```

**Unique features:**
- Role-scoped tool allowlists (qa agents get read-only tools, docs agents get write-only, etc.)
- Structured output via `--json-schema` enforcing `{status, summary, files_changed, exit_reason}`
- Automatic fallback model chain: opus -> sonnet -> haiku
- Effort-to-max-turns mapping: max=100, high=50, medium=30, low=15
- Rate limit probing: real API call to detect account-level limits before spawning
- `--permission-mode bypassPermissions` for autonomous execution
- `--agents` flag for per-task subagent definitions
- `--append-system-prompt` for orchestration context injection
- MCP config injection from `~/.claude/mcp.json` + project overrides, passed with
  `--strict-mcp-config` so Claude Code does not add the servers it discovers itself
  (`claude mcp add` scopes, a repo's `.mcp.json`, plugins, connectors)
- Stream-JSON output format for real-time parsing

**Model mapping:**
| Short name | Claude model ID |
|------------|----------------|
| `opus` | `claude-opus-4-7` |
| `sonnet` | `claude-sonnet-4-6` |
| `haiku` | `claude-haiku-4-5-20251001` |

**Env vars:** `ANTHROPIC_API_KEY` (required).

**Best for:** Primary workhorse. Use for all task types. Opus for architecture/security, sonnet for features/tests, haiku for docs/formatting.

---

### codex (OpenAI Codex CLI)

**Install:**
```bash
npm install -g @openai/codex
```

**Unique features:**
- Unattended mode via `--sandbox workspace-write` (or `--dangerously-bypass-approvals-and-sandbox` when the dangerous-mode strategy is declared `always-on` or host isolation is declared as `container` or `vm`)
- JSON output with `--json`
- Output written to a `.last-message.txt` file
- Tier detection from API key format (`sk-proj` = Pro, `sk-` = Plus, other = Free)

**Model mapping:** Direct pass-through of `model_config.model` (e.g., `gpt-5`, `gpt-5-mini`).

**Env vars:** `OPENAI_API_KEY` (required), `OPENAI_ORG_ID` (optional, triggers Enterprise tier), `OPENAI_BASE_URL` (optional).

> **`OPENAI_BASE_URL` requires a Responses API endpoint.** codex >= 0.152 speaks only
> the Responses API — `wire_api = "chat"` is a hard startup error, not a fallback. An
> endpoint that serves only `/v1/chat/completions` cannot drive codex at all, however
> OpenAI-compatible it is otherwise. See [#5314](https://github.com/sipyourdrink-ltd/bernstein/issues/5314).
>
> **Sandbox.** codex implements `--sandbox workspace-write` with bubblewrap, which cannot
> start in a capability-dropped container on a kernel without unprivileged user namespaces.
> Every shell call is then refused while the run still exits 0. The adapter now detects
> that and marks the run `permission_denied` rather than reporting success.
>
> **Declared host isolation.** An operator running the CLI inside a container or VM they
> control can state that the process is already isolated, and the adapter then spawns
> without codex's own sandbox instead of failing inside it. Two config keys carry the
> declaration, resolved through the usual precedence chain
> ([global config](../operations/global-config.md)):
>
> | Key | Env var | Values |
> |---|---|---|
> | `host_isolation_tier` | `BERNSTEIN_HOST_ISOLATION_TIER` | `none` (default), `process`, `container`, `vm` |
> | `host_isolation_evidence` | `BERNSTEIN_HOST_ISOLATION_EVIDENCE` | Free text describing the isolation |
>
> ```bash
> bernstein config set host_isolation_tier container
> bernstein config set host_isolation_evidence "read-only rootfs, cap-drop ALL, no-new-privileges"
> ```
>
> `container` and `vm` drop codex's sandbox: both are a boundary that replaces what
> bubblewrap would have supplied. `process` and `none` keep it — seccomp or a restricted
> user confines the agent's own commands without giving codex the user namespace it needs.
> A value outside that set is rejected and the sandbox stays on.
>
> The declaration is written to the HMAC audit chain as a
> `sandbox.host_isolation_declared` event before the first spawn, recording the tier, the
> evidence, the config layer it came from, and whether the sandbox was consequently
> dropped — so a run can be reconstructed afterwards without guessing which posture was in
> force. The adapter also logs one warning per run naming the tier and the evidence.
>
> This is narrower than the escalated dangerous-mode strategy, which drops the sandbox and
> the approval surface together and records no reason. Prefer the declaration.
> See [#5341](https://github.com/sipyourdrink-ltd/bernstein/issues/5341).

**Best for:** Tasks that benefit from OpenAI's reasoning models. Good complement to Claude for provider diversity.

---

### gemini (Google Gemini CLI)

**Install:**
```bash
npm install -g @google/gemini-cli
```

**Unique features:**
- YOLO mode (`--yolo`) for autonomous execution
- JSON output format
- Tier detection: GCP project = Enterprise, `AIza` key prefix = Pro
- Supports both `GOOGLE_API_KEY` and `GEMINI_API_KEY`

**Model mapping:** Direct pass-through (e.g., `gemini-pro`, `gemini-flash`).

**Env vars:** `GOOGLE_API_KEY` or `GEMINI_API_KEY` (one required), `GOOGLE_CLOUD_PROJECT` (optional, Enterprise tier), `GOOGLE_APPLICATION_CREDENTIALS` (optional).

**Best for:** Free tier users (generous free quota). Cost-effective for medium-complexity tasks. Good as a tertiary provider for rate-limit resilience.

**Lane split:** the `gemini` key covers the enterprise / API-key lane; consumer-lane operators should route through the separate `agy` adapter (see [agy.md](agy.md)), which is also registered as `antigravity`.

---

### agy (Google Antigravity successor CLI)

Successor CLI for the discontinued non-enterprise hosted Gemini backend. A
separate adapter from `gemini`, which stays on the enterprise / API-key
lane. The `antigravity` registry key is an alias of `agy`. See [agy.md](agy.md) for the full
split and configuration knobs.

---

### aider

**Install:**
```bash
pip install aider-chat
# or
pipx install aider-chat
```

**Unique features:**
- Non-interactive mode via `--message` + `--yes-always`
- Auto-commits each change (clean worktree history)
- Larger repo map (`--map-tokens 2048`) for better codebase navigation
- No auto-lint (orchestrator handles linting)
- Multi-provider: works with Anthropic, OpenAI, and Azure models
- A task's `owned_files` are passed as `--file`, so aider edits them without asking. Only relative paths to existing files inside the worktree and outside `.git` are passed. Globs, directories, hard-linked files and files that do not exist yet are not passed. The check filters mistakes in a task and is not a security boundary: a file can change before aider opens it. Container, sandbox, runtime-bridge and in-process launches do not forward the files
- For an OpenAI-compatible gateway, set `openai-api-base:` in `~/.aider.conf.yml` and name a provider-prefixed model such as `openai/<name>`

**Model mapping:**
| Short name | Aider model ID |
|------------|---------------|
| `opus` | `anthropic/claude-opus-4-7` |
| `sonnet` | `anthropic/claude-sonnet-4-6` |
| `haiku` | `anthropic/claude-haiku-4-5-20251001` |
| `gpt-5` | `openai/gpt-5` |
| `gpt-5-mini` | `openai/gpt-5-mini` |

**Env vars:** `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `AZURE_OPENAI_API_KEY` (at least one).

**Best for:** Focused file-editing tasks. Particularly good when you want per-change commits in the worktree history.

---

### amp (Sourcegraph Amp)

**Install:**
```bash
npm install -g @sourcegraph/amp
```

**Unique features:**
- Headless mode (`--headless`)
- Supports both Anthropic and OpenAI models with provider-prefixed IDs

**Model mapping:**
| Short name | Amp model ID |
|------------|-------------|
| `opus` | `anthropic:claude-opus-4-7` |
| `sonnet` | `anthropic:claude-sonnet-4-6` |
| `gpt-5` | `openai:gpt-5` |
| `o3` | `openai:o3` |

**Env vars:** `ANTHROPIC_API_KEY` or `OPENAI_API_KEY`, plus optional `SRC_ENDPOINT`, `SRC_ACCESS_TOKEN` for Sourcegraph integration.

**Best for:** Teams already using Sourcegraph for code search. Codebase-aware context from Sourcegraph indexing.

---

### qwen

**Install:** No separate CLI install required - Qwen uses OpenAI-compatible APIs via env vars.
Optionally install the web search extension:
```bash
pip install tavily-python  # for web search support
```

**Unique features:**
- OpenAI-compatible endpoint routing with multiple free/cheap providers
- Auto-detects provider from env vars: OpenRouter (paid/free), Together, Oxen, G4F
- Maps Bernstein tier names to native Qwen models (opus -> qwen3.6-plus, haiku -> qwen3-coder-plus)
- Optional Tavily web search integration

**Provider tiers:**
| Provider | Tier | RPM | TPM |
|----------|------|-----|-----|
| OpenRouter (paid) | Pro | 200 | 20,000 |
| OpenRouter (free) | Free | 20 | 2,000 |
| Together | Plus | 60 | 6,000 |
| Oxen | Pro | 100 | 10,000 |
| G4F | Free | 10 | 1,000 |

**Env vars:** Provider-specific (see `LLMSettings`).

**Best for:** Cost-sensitive deployments. Free-tier usage through OpenRouter or G4F. Good for low-complexity tasks where you want to avoid Anthropic/OpenAI costs.

---

### ollama (Local LLMs)

**Install:**
```bash
# Install Ollama
curl -fsSL https://ollama.ai/install.sh | sh
# Pull a model
ollama pull qwen2.5-coder:7b      # fast, low VRAM
ollama pull qwen2.5-coder:32b     # best quality
ollama pull deepseek-r1:70b       # strongest reasoning (requires 40+ GB VRAM)
ollama pull deepseek-v4-flash     # 284B / 13B-active MoE, fits a single H100/A100
# Install aider as the coding frontend
pip install aider-chat
```

**Unique features:**
- Zero cloud API cost
- Uses Aider as the coding frontend with Ollama as the LLM backend
- Works in air-gapped and privacy-sensitive environments
- Supports all Ollama-compatible models
- **DeepSeek V4 + EU-residency guard** - when the requested model is `deepseek-v4-flash` or `deepseek-v4-pro` (or the adapter is constructed with `eu_residency=True`), `spawn()` refuses to dispatch against any host that is not loopback, RFC-1918, IPv6 unique-local, or an internal-suffix FQDN. Octet-aware host parsing catches the `10.example.com` / `192.168.evil.tld` rebinding shape. See the [DeepSeek V4 page](deepseek.md) for the full guard surface.

**Model mapping:**
| Short name | Ollama / vLLM model |
|------------|--------------------|
| `opus` | `deepseek-r1:70b` |
| `sonnet` | `qwen2.5-coder:32b` |
| `haiku` | `qwen2.5-coder:7b` |
| `codellama` | `codellama` |
| `deepseek-r1` | `deepseek-r1` |
| `deepseek-v4-flash` | `deepseek-v4-flash` (single-GPU Ollama) |
| `deepseek-v4-pro` | `deepseek-v4-pro` (vLLM tensor-parallel) |
| `phi4` | `phi4` |

**Env vars:** None required. The adapter sets `OLLAMA_API_BASE` and `OLLAMA_HOST` for the aider child from its `base_url` constructor argument (default `http://localhost:11434`), overwriting any value in the parent environment. To reach a remote Ollama or a vLLM `/v1` endpoint (for example for `deepseek-v4-pro`), register an `OllamaAdapter(base_url=...)` instance with `register_adapter`; setting the env vars alone has no effect. aider/litellm treats Ollama and vLLM interchangeably over the OpenAI-compatible wire format.

**Prerequisites:** `ollama` running locally + `aider-chat` installed + model pulled (`ollama pull qwen2.5-coder:7b`).

**Best for:** Air-gapped environments, privacy-sensitive code, cost-zero experimentation, local development without API keys, EU-residency deployments running DeepSeek V4 inside the customer perimeter.

---

### cody (Sourcegraph Cody)

**Install:**
```bash
npm install -g @sourcegraph/cody
```

**Model mapping:** Uses `provider::version::model` format (e.g., `anthropic::2025-05-14::claude-sonnet-4-6`).

**Env vars:** `SRC_ACCESS_TOKEN` (required), `SRC_ENDPOINT` (default: `https://sourcegraph.com`).

**Best for:** Sourcegraph-integrated workflows with codebase-level context. Cody's indexing gives agents repo-wide semantic search without manual context injection.

---

### cursor

**Install:** `curl https://cursor.com/install -fsS | bash` (macOS/Linux/WSL). The binary on PATH is `cursor-agent`.

**Unique features:**
- Print mode driven by `cursor-agent -p` with `--trust` and `--approve-mcps`
- MCP config injection by writing `<workdir>/.cursor/mcp.json` (there is no `--add-mcp` flag)
- Auth via OAuth session in `~/.cursor/` (no env vars needed)

**Best for:** Teams with Cursor subscriptions who want to use Cursor's model routing and built-in context features without managing API keys per agent.

---

### goose (Block)

**Install:**
```bash
curl -fsSL https://github.com/aaif-goose/goose/releases/download/stable/download_cli.sh | bash
# or via Homebrew (macOS)
brew install --cask block-goose
```

**Unique features:**
- Headless `goose run --text` with `--no-session` and a `--max-turns` cap derived from effort
- Provider configured via `~/.config/goose/config.yaml`
- Supports extensions/plugins via goose's built-in extension system

**Env vars:** Depends on configured model provider (e.g., `ANTHROPIC_API_KEY` for Claude models).

**Best for:** Teams already using Block's Goose for autonomous task execution. Goose's extension ecosystem works within Bernstein-orchestrated runs.

---

### openai_agents (OpenAI Agents SDK v2)

**Install:**
```bash
pip install 'bernstein[openai]'
```

**Unique features:**
- Wraps the OpenAI Agents SDK v2 (`agents.Agent` + `Runner.run_sync`) in a subprocess
- Structured JSONL event stream: `start`, `tool_call`, `tool_result`, `usage`, `completion`
- Pluggable sandbox providers exposed through the SDK: `unix_local`, `docker`, `e2b`, `modal`
- Rate-limit detection via SDK exception classes mapped to Bernstein's back-off
- MCP bridging: Bernstein-managed MCP servers are forwarded through the runner manifest; the SDK never spawns its own MCP children
- Cost tracking from emitted `usage` events (`gpt-5`, `gpt-5-mini`, `o4` pricing rows)

**Env vars:** `OPENAI_API_KEY` (required), plus optional `OPENAI_BASE_URL`, `OPENAI_ORGANIZATION`, `OPENAI_PROJECT`.

**Best for:** OpenAI plans that benefit from SDK-native tool-use, sandboxed execution (E2B / Modal), or where the Agents SDK event protocol is a better fit than the `codex` CLI. See the [dedicated `openai_agents` doc](openai-agents.md) and the [decision guide](openai-agents-comparison.md) for when to pick `openai_agents` vs `codex` vs `claude`.

---

### continue

**Install:**
```bash
npm install -g @continuedev/cli
```

**Unique features:**
- Config-driven model and context setup via `~/.continue/config.yaml`
- MCP managed via config file (not runtime injection)
- Supports all major providers via config: Anthropic, OpenAI, Google, Ollama, and more

**Env vars:** Provider-specific keys as configured in `~/.continue/config.yaml`.

**Best for:** Teams with existing Continue.dev configurations. Bernstein reuses your current model setup without duplicating API key management.

---

### opencode

**Install:**
```bash
curl -fsSL https://opencode.ai/install | bash
# or via npm
npm install -g opencode-ai
```

**Unique features:**
- Multi-provider support (OpenAI, Anthropic, Google, OpenRouter, xAI)
- JSON output format via `--format json`
- Auth via `opencode auth login` or env vars

**Env vars:** `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GOOGLE_API_KEY`, or `OPENROUTER_API_KEY` depending on configured provider.

**Best for:** Multi-provider setups wanting a single CLI interface. OpenCode normalizes provider differences so you can switch backends by changing one config value.

---

### kiro (AWS)

**Install:** Download from [kiro.dev](https://kiro.dev). The `kiro` CLI is bundled with the desktop app.

**Unique features:**
- Non-interactive chat mode with `--trust-all-tools`
- Model selection controlled by Kiro settings (no per-run flag)
- AWS auth integration (`AWS_PROFILE`, `AWS_REGION`)

**Env vars:** `AWS_PROFILE` (optional), `AWS_REGION` (optional), `AWS_ACCESS_KEY_ID` + `AWS_SECRET_ACCESS_KEY` (if not using a profile).

**Best for:** AWS-centric teams using AWS-managed AI services. Kiro's AWS Bedrock integration means billing goes through your existing AWS account.

---

### kilo (Kilo Code)

**Install:**
```bash
npm install -g @kilocode/cli
```

(The `kilocode` package on npm is an empty placeholder with no binary.)

**Invocation:** `kilo run --model <provider/model> --auto -- '<prompt>'`.

**Unique features:**
- ACP/MCP protocol support
- MCP servers come from Kilo's own configuration (`kilo mcp`); `kilo run` has no flag that takes them, so servers passed for a task are logged as not delivered
- Auto-approve mode (`--auto`)
- Provider routing through the providers configured in Kilo

**Best for:** Teams already using Kilo Code. Kilo's ACP support means it can participate in Bernstein's agent-to-agent communication protocols.

---

### iac (Infrastructure as Code)

**Unique features:**
- Not an LLM adapter. Runs Terraform or Pulumi plan+apply sequences.
- Enforces dry-run safety: plan/preview always runs before apply.
- Auto-detects available IaC tool (Terraform first, then Pulumi).

**Best for:** Infrastructure tasks in the orchestration pipeline. Pair with an LLM adapter for generating the IaC code, then use `iac` for applying it.

---

### generic

**Unique features:**
- Wraps any CLI command with configurable flags
- Constructor args: `cli_command`, `prompt_flag`, `model_flag`, `extra_args`, `display_name`
- Used as fallback when `cli: generic` is set in config

**Best for:** Integrating unlisted CLIs. Prototype adapter for new tools before writing a dedicated adapter.

---

### cloudflare (removed)

The Cloudflare Agents SDK adapter (registry key `cloudflare`) was removed: it refused every spawn and had no working invocation path. Configuring `cli: cloudflare` now fails with an error that points to the supported path below. See [Cloudflare adapters](../cloudflare/cloudflare-adapters.md).

---

### codex_cloudflare (Codex on Cloudflare Sandboxes)

Runs OpenAI Codex inside a Cloudflare sandbox container, driven over HTTP through
a bridge Worker the operator deploys (`@cloudflare/sandbox` 0.12.4, API contract
`1.0.0`).

**Unique features:**
- Container-isolated execution off the orchestrator host, over REST + SSE
- Output streamed as it arrives (base64 SSE frames decoded per chunk), not buffered to the end
- Workspace seeded and collected as a tar (`hydrate` / `persist`), returning a real file diff
- Cancellation issues the explicit sandbox delete, so remote work actually stops
- Records content-addressed sandbox evidence that signs into a selection receipt

**Prerequisites:** a Cloudflare Workers Paid plan, an operator-deployed bridge
Worker with its `SANDBOX_API_KEY` secret set, and a container image carrying the
`codex` CLI at `instance_type` `standard-3` or larger. Unconfigured, every method
refuses — it never falls back to local execution.

**Configuration:** `CodexSandboxConfig` with `bridge_url`, `bridge_api_key`,
`openai_api_key`, `workdir`, `agent_command`, `extra_env`,
`max_execution_minutes`, `request_timeout_seconds`, `persist_excludes`,
`require_supported_api_version`. Per-request memory/CPU sizing and network
restriction are absent: container sizing is a deploy-time wrangler setting and the
bridge applies no egress restrictions.

**Status:** built against the published bridge contract with recorded HTTP and SSE
fixtures; end-to-end verification against a live deployment is pending.

**Best for:** running Codex off-host in a container you control, when you already
run on Cloudflare. See [Codex on Cloudflare Sandboxes](../cloudflare/cloudflare-codex-sandbox.md)
for deploy steps, the authentication warning, and the stated limitations.

---

### droid (Factory AI)

**Install:** `curl -fsSL https://app.factory.ai/cli | sh`

**Env vars:** `FACTORY_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`.

**Best for:** Teams on Factory AI's managed runtime who want Bernstein to orchestrate parallel `droid` sessions.

---

### copilot (GitHub Copilot)

**Install:** `npm install -g @github/copilot`

**Env vars:** `COPILOT_GITHUB_TOKEN`, `GH_TOKEN`, `GITHUB_TOKEN` (in order of precedence).

**Invocation:** `copilot -p '<prompt>' -s --allow-all-tools --no-ask-user --model <model>`. The non-interactive print mode (`-p`) runs a single prompt and exits; `-s` keeps stdout to the agent's final response; `--allow-all-tools` plus `--no-ask-user` make the run autonomous so it never blocks on a permission prompt or a clarifying question. `--model` passes through (`auto` lets Copilot pick); Claude tier names map to `auto`. The deterministic session id is pinned via `--session-id` for replay isolation.

**Best for:** GitHub-Copilot-subscribed teams who want to reuse existing GitHub auth.

---

### hermes (Nous Research)

**Install:** `curl -fsSL https://raw.githubusercontent.com/NousResearch/hermes-agent/main/scripts/install.sh | bash`

**Env vars:** `NOUS_API_KEY` (the `nous-api` provider), `OPENROUTER_API_KEY`, `FIREWORKS_API_KEY`, `NOVITA_API_KEY`, `DEEPINFRA_API_KEY`, `GOOGLE_API_KEY`, `GEMINI_API_KEY`, `GLM_API_KEY`, `KIMI_API_KEY`, `MINIMAX_API_KEY`, `HF_TOKEN`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `HERMES_HOME`. `HOME` is forwarded for every adapter, so a provider configured interactively through the CLI's own setup is picked up from its config file without any of these being set.

**Invocation:** `hermes --oneshot='<prompt>'`. One-shot mode runs a single prompt and exits, printing only the final response. The prompt is passed inside the flag rather than as a following argument for two reasons: this CLI has no top-level positional parameter, so a bare prompt is parsed as a subcommand name and the process exits 2; and a prompt beginning with a dash would otherwise be read as flags. Empty prompts are refused before spawning — one-shot dispatches on the prompt being truthy, so a blank one starts an interactive session — and stdin is closed so no interactive path can block until the task timeout.

**Permissions:** one-shot auto-bypasses approvals and offers no opt-out, which is why the capability contract declares this adapter `always-on` on the permission axis.

Note what that means for containment. Bernstein gives each task its own worktree and spawns the agent with that as its working directory, but the direct spawn path mediates no filesystem access — the wrapper it goes through provides process visibility, not a sandbox. Since this agent will not stop to ask, a run can read or write any path the bernstein process itself can reach. Treat the worktree as where the work is expected to happen, not as a boundary that is enforced. Configure a sandbox backend if the boundary needs to hold; see `docs/sandbox/`.

**Best for:** Teams running Nous Research's Hermes open-weight models.

---

### charm (Crush)

**Install:** `npm install -g @charmland/crush`

**Env vars:** `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `OPENROUTER_API_KEY`, `GROQ_API_KEY`.

**Best for:** Terminal-first workflows; pairs naturally with other Charm tooling.

---

### auggie (Augment Code)

**Install:** `npm install -g @augmentcode/auggie`

**Env vars:** `AUGMENT_SESSION_AUTH` (the JSON `auggie login` writes to `~/.augment/session.json`), or `AUGMENT_API_TOKEN` with `AUGMENT_API_URL`. Spawned with `--print`, so a missing login fails at once instead of waiting for a terminal.

**Best for:** Monorepos using Augment's context engine for repo-scale retrieval.

---

### kimi (Moonshot)

**Install:** `uv tool install kimi-cli==1.51.0`

kimi-cli is archived upstream. Its final release, 1.52.0, no longer runs the
agent: `kimi --yolo -c <prompt>` prints a deprecation notice and exits 0, so a
worker on 1.52.0 does nothing and reports success. Pin 1.51.0, the last
release that runs. Moonshot's successor is Kimi Code CLI, which this adapter
does not drive yet (#6264).

**Env vars:** `KIMI_API_KEY`, `MOONSHOT_API_KEY`.

**Best for:** Long-context tasks that benefit from Kimi K2's extended window.

---

### rovo (Atlassian Rovo CLI)

**Install:**
```bash
bash <(curl -fsSL https://teamwork-graph.atlassian.com/cli/rovo-install)
```

On Windows, run `irm https://acli.atlassian.com/plugins/rovodev/install.ps1 | iex`
in PowerShell. Both commands come from Atlassian's
[Rovo CLI announcement](https://community.atlassian.com/forums/discussion/3315222/introducing-rovo-cli-beta).
Sign in once with `rovo login` before the first run: Rovo CLI does not reuse a
Rovo Dev CLI sign-in.

**Command:** `rovo run --yolo <prompt>`. When `rovo` is not on `PATH` but `acli`
is, the adapter runs Rovo Dev CLI instead, as `acli rovodev run --yolo <prompt>`.
Rovo Dev CLI reaches end of life in early 2027.

**Env vars:** `ATLASSIAN_API_TOKEN`, `ACLI_TOKEN`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`.

**Best for:** Atlassian-integrated teams who want Jira/Confluence context inside agent runs.

---

### cline

**Install:** `npm install -g cline`

**Env vars:** `CLINE_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `OPENROUTER_API_KEY`.

**Best for:** Cline users in VS Code who want the same agent behavior under Bernstein.

---

### codebuff

**Install:** `npm install -g codebuff`

**Env vars:** `CODEBUFF_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`.

**Best for:** Multi-file refactors that benefit from Codebuff's buffered-diff workflow.

---

### pi

**Install:** `npm install -g @mariozechner/pi-coding-agent`

**Env vars:** `PI_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `OPENROUTER_API_KEY`.

**Best for:** Scripted pipelines that want a small, low-ceremony CLI wrapper.

---

### mistral (Mistral Vibe)

**Install:** `curl -LsSf https://mistral.ai/vibe/install.sh | bash`

**Env vars:** `MISTRAL_API_KEY`.

**Best for:** Teams standardized on Mistral (Codestral, Mistral Large) for code generation.

---

### autohand

**Install:** `npm install -g autohand-cli`

**Env vars:** `AUTOHAND_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`.

**Best for:** Workflows that need chained tool calls inside a single agent run.

---

### forge (forgecode.dev)

**Install:** `curl -fsSL https://forgecode.dev/cli | sh`

**Env vars:** `FORGE_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `OPENROUTER_API_KEY`.

**Best for:** Teams on Forge's agent runtime who want Bernstein to manage parallel sessions.

---

### openhands (OpenHands)

**Install:** `uv tool install openhands --python 3.12` (Python 3.12+ required).

**Env vars:** `LLM_API_KEY`, `LLM_MODEL`, `LLM_BASE_URL` (OpenHands-native), plus `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` (LiteLLM provider keys).

**Invocation:** `openhands --headless --override-with-envs -t '<task>'`. The `--override-with-envs` flag is mandatory - without it OpenHands ignores env vars and reads persisted config from `~/.openhands/agent_settings.json`.

**Best for:** Teams who want OpenHands' autonomous multi-step loop (plan + edit + execute) as a single Bernstein agent. Bernstein wraps the whole loop and only sees the final exit code; OpenHands' own sub-agent steps are not visible to Bernstein's accounting.

---

### open_interpreter (Open Interpreter)

**Install:** `pip install open-interpreter`

**Env vars:** `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` (Open Interpreter uses LiteLLM).

**Invocation:** `interpreter -y --model <model> '<prompt>'`. The `-y` (auto-run) flag is mandatory - without it the subprocess hangs forever on the per-code-block confirmation prompt.

**Best for:** Tasks that benefit from Open Interpreter's local code-execution loop. Bernstein's worktree isolation handles the host-level sandbox concern.

---

### gptme

**Install:** `pipx install gptme`

**Env vars:** `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `OPENROUTER_API_KEY`.

**Invocation:** `gptme -n -m <model> '<prompt>'`. The `-n` (`--non-interactive`) flag implies `--no-confirm` and exits when the prompt is complete.

**Best for:** Lightweight terminal coding sessions. gptme is a general-purpose agent (code + shell + browser tools); Bernstein invokes it for coding tasks and leaves the browser tooling unused.

---

### plandex (Plandex)

**Install:** `curl -sL https://plandex.ai/install.sh | bash`

**Env vars:** `PLANDEX_API_KEY`, `PLANDEX_ENV`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `OPENROUTER_API_KEY`.

**Invocation:** `plandex tell '<prompt>' --apply --auto-exec --skip-menu --stop`. The full flag combo is required to bypass Plandex's interactive REPL - `--auto-exec` skips per-command approval, `--apply` applies pending changes, `--skip-menu` avoids the post-response menu, `--stop` exits after one response.

**Server requirement:** Plandex uses a client-server architecture. The CLI must reach Plandex Cloud or a self-hosted server (default `http://localhost:8099`). When no server is reachable, `plandex` exits early with a connection error and Bernstein surfaces it via the standard early-exit fast-fail path.

**Best for:** Teams on Plandex's plan-first workflow who want Bernstein to drive the full plan-and-execute loop as one agent.

---

### aichat

**Install:** `cargo install aichat` (or `brew install aichat`).

**Env vars:** `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `OPENROUTER_API_KEY`, `GROQ_API_KEY`, `GEMINI_API_KEY`.

**Invocation:** `aichat -m <model> -- '<prompt>'`. Prompt is positional; `--` terminates flags so prompts beginning with `-` are not misparsed.

**Best for:** Lightweight tasks where a thin LLM CLI (no built-in repo navigation) is enough. AIChat does not replace coding-specific agents; use it for cost-sensitive simple tasks or as a fallback provider.

---

### letta_code (Letta Code)

**Install:** `npm install -g @letta-ai/letta-code`

**Env vars:** `LETTA_API_KEY`, `LETTA_BASE_URL`, plus `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` for the underlying model.

**Invocation:** `letta --output-format stream-json --permission-mode unrestricted -p '<prompt>' --new-agent`. No `--conversation`: letta refuses it beside `--new-agent` and exits before the prompt runs; the new agent's conversation id is read from the stream's envelope. The `-p` flag is the documented one-off prompt mode; `--permission-mode unrestricted` is passed on every spawn because the adapter declares its dangerous-mode strategy as `cli-flag`.

**Caveats:** Letta Code's signature feature is cross-task memory via Letta Cloud. **Bernstein wraps Letta as a leaf-node one-shot agent** - Bernstein does not coordinate Letta's memory across tasks. Cross-task memory still works in Letta's own backend; it's just opaque to Bernstein's accounting and routing.

**Best for:** Teams running Letta Cloud who want one-shot Letta sessions inside a larger Bernstein plan.

---

### junie (JetBrains Junie)

**Install:** `curl -fsSL https://junie.jetbrains.com/install.sh | bash`

**Env vars:** Provider-keyed by routed model - `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GOOGLE_API_KEY`, `GEMINI_API_KEY`, `XAI_API_KEY`, `OPENROUTER_API_KEY`, `GH_COPILOT_TOKEN`, `MISTRAL_API_KEY`. Set `JUNIE_PROVIDER=<name>` so the adapter forwards the right key bundle.

**Invocation:** `junie run --headless --model <id> --prompt-file <path>`. The prompt lives on disk under `.sdd/runtime/` so multi-line prompts and shell metacharacters round-trip cleanly; `--headless` suppresses the interactive TUI so the process exits when the model finishes the response.

**Network policy:** the adapter pins the network allowlist to the provider-specific endpoint (`api.anthropic.com`, `api.openai.com`, `generativelanguage.googleapis.com`, etc.) for whichever provider env was forwarded, so a routed `JUNIE_PROVIDER=anthropic` run cannot accidentally reach OpenAI.

**Best for:** JetBrains-shop teams that already run Junie's BYOK multi-provider router and want Bernstein to drive parallel sessions across providers without re-implementing the routing layer.

---

### q_dev (AWS Q Developer, legacy `q` CLI)

**Install:** `brew install --cask amazon-q` (macOS) or the AWS-hosted `.deb`/`.rpm` packages (Linux). The Linux AppImage works for sandboxed installs.

**Env vars:** none directly - `q` reads its bearer token from the on-disk login cache that `q login` writes. Cache lives under XDG paths on Linux/macOS and `%LOCALAPPDATA%` on Windows. The adapter refuses to spawn when no plausible cache directory is present and surfaces a clear "run `q login`" message rather than letting the CLI dump an authentication stack-trace into the agent log.

**Invocation:** `q chat --no-interactive --trust-all-tools "<prompt>"`. Both flags are required for unattended runs - missing either deadlocks the CLI on stdin (upstream issue #1951).

**Auth backends:** AWS Builder ID (free, personal account) or IAM Identity Center (enterprise SSO). When the spawn env carries an Identity Center session, `q`'s tool calls execute with **the user's IAM Identity Center role** - route infra-touching tasks (Terraform plans, AWS resource mutations) through `iac` or scope the role narrowly instead.

**Project status:** the upstream `aws/amazon-q-developer-cli` repo is deprecated and rebranded as Kiro CLI (`kiro-cli`, see [`kiro` adapter](#kiro-aws)). The legacy `q` binary continues to ship for existing installs and the documented `--no-interactive --trust-all-tools` surface is unchanged; this adapter targets that legacy surface so users on the original Builder ID flow keep working without a forced Kiro migration.

**Best for:** AWS shops on the original Builder ID flow that have not yet migrated to Kiro CLI, and Identity Center deployments that already scope a narrow role for the agent session.

---

### mock (Testing only)

Simulates agent behavior for unit and integration tests. Not for production use.

---

## Orchestrator Delegation Adapters

The adapters profiled above wrap **CLI coding agents** - tools that execute one task per invocation. The `devin_terminal` and `clm` adapters live alongside them in `registry.py`; their module docstrings carry the full configuration surface, and `clm` has its own [page](clm.md). The two below wrap **other CLI orchestrators** as if each were a single agent. Bernstein hands the wrapped tool a prompt or plan and only sees the final exit code and combined log; sub-agent costs and quality gates *inside* the wrapped orchestrator are not visible to Bernstein. This is leaf-node delegation, not deep meta-orchestration.

Use these when you have an existing workflow built on Composio or ralphex and want to drop it into one step of a larger Bernstein plan, rather than re-implementing it natively.

### composio (Composio Agent Orchestrator, `@aoagents/ao`)

**Install:** `npm install -g @aoagents/ao`

**Env vars:** `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GITHUB_TOKEN`, plus optional `COMPOSIO_API_KEY` / `AO_PROJECT_ID`. Composio inherits credentials from whichever underlying agent plugin (`codex`, `claude-code`, …) it's configured with - there is no dedicated key.

**Invocation:** `ao spawn --prompt "<text>"` - the documented non-interactive entry point. The companion `ao start` is interactive (boots a tmux + dashboard) and is unsuitable for headless use. With no `ao start` running, `ao spawn` prints a benign warning that "AO is not running - lifecycle polling is inactive." The session still completes; the warning is expected for leaf-node delegation.

**Best for:** Teams already running Composio's TypeScript orchestrator who want to keep that workflow as a step inside a Bernstein plan.

---

### ralphex (umputun/ralphex)

**Install:** `go install github.com/umputun/ralphex/cmd/ralphex@latest`

**Env vars:** `ANTHROPIC_API_KEY` (ralphex shells out to Claude Code internally), plus `CLAUDE_CONFIG_DIR` / `RALPHEX_CONFIG_DIR` if non-default.

**Invocation:** Ralphex consumes a markdown plan file rather than a prompt string. The adapter materialises the Bernstein prompt into `.sdd/runtime/<session>-plan.md` with a minimal `### Task 1` checkbox block (the format ralphex requires) and runs `ralphex --no-color <plan-file>`. The `--plan "<text>"` flag exists in ralphex but invokes an interactive fzf picker, so it can't be used headlessly.

**Caveats:** Ralphex must run from a git repo root and creates branches and commits on its own as part of its plan-walking flow. Bernstein already isolates agents in worktrees so this is safe, but operators should know.

**Best for:** Teams using ralphex's single-pass plan walker over Claude Code who want to stitch it into a multi-step Bernstein plan without rewriting it.

---

## Support Modules

In addition to the CLI agent adapters above, the adapter package includes
support modules that provide cross-cutting infrastructure:

| Module | Purpose |
|--------|---------|
| `acp_channel` | Binds an ACP-speaking CLI's JSON-RPC lifecycle onto the content-addressed event journal (no stdout parser) |
| `caching_adapter` | Prompt prefix deduplication and response reuse wrapper |
| `claude_agents` | Per-task Claude Code subagent definitions for `--agents` flag |
| `claude_exit_codes` | Maps Claude Code exit codes to Bernstein lifecycle enums |
| `claude_stream_parser` | Parses Claude Code `--output-format stream-json` events |
| `conformance` | Golden-transcript replay and adapter conformance validation |
| `env_isolation` | Environment variable filtering to prevent credential leakage |
| `manager` | Spawns the internal Python ManagerAgent |
| `plugin_sdk` | Base classes and utilities for third-party adapter plugins |
| `registry` | Adapter discovery and registration (entry-point and runtime) |
| `skills_injector` | Injects per-task Claude Code skills into worktrees before spawn |

---

## Declaring ACP as the event channel

Most adapters read lifecycle signals from stdout: either the newline-delimited
JSON of a stream-json CLI (`EventChannel.STREAM_JSON`) or the canonical
`BERNSTEIN:<KIND>` text grammar (`EventChannel.TEXT_SIGNALS`). Both are bespoke
parsing paths, and when an upstream CLI changes its output format the parser
drifts. For a CLI that can speak the Agent Client Protocol, that failure class
is avoidable: declare `EventChannel.ACP` and the adapter consumes typed
JSON-RPC lifecycle events over the client transport with no text parser at all.

**How to declare it.** Add an `EventChannel.ACP` row for the adapter in
`STRATEGY_MATRIX` (`src/bernstein/adapters/_contract.py`):

```python
"my_agent": AdapterStrategy(event_channel=EventChannel.ACP),
```

`kilo` and `kimchi` declare this channel in `STRATEGY_MATRIX`. `kimchi` is spawned through `run_acp_channel` (`--mode acp`); `kilo`'s spawn path still runs `kilo run --prompt ... --yes` without the ACP transport.

**What the channel does.** The upstream CLI is spawned as an ACP subprocess
speaking line-delimited JSON-RPC. Every inbound frame is validated at the
schema boundary (`validate_request` / `validate_response`) and journaled
content-addressed into the run's Merkle-chained `EventJournal`: each event row
carries the SHA-256 of its canonical bytes. The lifecycle is driven from the
structured `stopReason` in the prompt response, never from stdout text, so an
upstream output-format change cannot drift it.

Because every event is content-addressed:

- Replaying a recorded ACP session yields byte-identical journal payload
  hashes, so the run's replay identity covers the agent's output.
- A mutated recorded event surfaces as a hash divergence naming the exact step
  (`compare_acp_journals`), rather than a silent drift a re-parse would miss.

**Conformance.** For an ACP adapter, lifecycle conformance is an event-schema
fixture (a recorded JSON-RPC frame sequence under
`tests/fixtures/acp/lifecycle/*.jsonl`) replayed through the same validated,
content-addressed transport the adapter uses at runtime, replacing the pinned
stdout golden transcript. See `replay_acp_event_fixture` in
`bernstein.adapters.conformance`.

The helper surface lives in `bernstein.adapters.acp_channel`
(`run_acp_channel`, `adapter_speaks_acp`) and the transport core in
`bernstein.core.protocols.acp.client`. The client-side ACP role is documented
next to `acp serve` in [interop/acp.md](../interop/acp.md).

---

## Adapter Selection Decision Tree

1. **Do you need zero cloud cost?**
   - Yes, and have GPU -> `ollama`
   - Yes, and want free tier API -> `gemini` or `qwen` (with free OpenRouter)

2. **Do you need the strongest reasoning?**
   - Claude Opus -> `claude` with `model: opus`
   - OpenAI GPT-5 -> `codex`, `openai_agents`, or `amp`
   - Want to compare both -> use `TierAwareRouter` with multiple providers

3. **Do you need structured output?**
   - `claude` (JSON schema enforced), `codex` (JSON), `gemini` (JSON), `openai_agents` (JSONL events), `opencode` (JSON)

4. **Do you need MCP support?**
   - `claude` (deepest), `openai_agents` (Bernstein-bridged), `cursor`, `kilo`

5. **Do you need pluggable sandbox execution (Docker / E2B / Modal)?**
   - `openai_agents` exposes the SDK-native sandbox providers
     (`unix_local`, `docker`, `e2b`, `modal`).

6. **Do you need air-gapped / self-hosted?**
   - `ollama` (local Ollama via Aider front-end)
   - `ollama` with `deepseek-v4-flash` (single-GPU) or `deepseek-v4-pro` (vLLM tensor-parallel) for the EU-residency profile - see [DeepSeek V4](deepseek.md)
   - `clm` for sovereign-AI customer-side gateways behind mTLS - see [CLM (Cyber Language Model)](clm.md)

7. **Do you need multi-provider diversity?**
   - Primary: `claude`, Secondary: `codex` or `gemini`, Tertiary: `qwen`
   - The `TierAwareRouter` handles failover, cost balancing, and rate-limit avoidance across providers automatically.

---

## Registering Custom Adapters

Two approaches:

**1. Entry point plugin:**
```python
# In your package's pyproject.toml:
[project.entry-points."bernstein.adapters"]
my_agent = "my_package.adapter:MyAdapter"
```
The adapter is discovered automatically on first use via `importlib.metadata.entry_points`.

**2. Runtime registration:**
```python
from bernstein.adapters.registry import register_adapter
from my_package import MyAdapter

register_adapter("my-agent", MyAdapter)
```

Your adapter must subclass `CLIAdapter` and implement `spawn()` returning a `SpawnResult` with `pid` and `log_path`.
