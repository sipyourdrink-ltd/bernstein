# `openai_agents` adapter

Bernstein's adapter for [OpenAI Agents SDK v2](https://openai.github.io/openai-agents-python/).
Wraps the SDK's `Agent` + `Runner` in a CLI-spawnable subprocess so the
existing Bernstein spawner can manage lifecycle, timeouts, rate-limit
back-off, and cost tracking the same way it does for every other coding
agent.

---

## Installation

The SDK is an optional dependency.  Install it with:

```bash
pip install 'bernstein[openai]'
```

or with uv:

```bash
uv add 'bernstein[openai]'
```

The adapter module itself loads without the SDK - `bernstein integrations list` will
list the adapter either way, but `spawn()` will fail with a clear error
until the extra is installed.

---

## Configuration

### Credentials

The adapter inherits four OpenAI env vars through Bernstein's credential
scoping:

| Variable | Purpose |
|----------|---------|
| `OPENAI_API_KEY` | API key (required) |
| `OPENAI_BASE_URL` | Custom endpoint (optional - proxies, Azure) |
| `OPENAI_ORGANIZATION` | Organization ID (optional - Enterprise tier detection) |
| `OPENAI_PROJECT` | Project ID (optional - per-project billing) |

Register per-agent scope in `.sdd/config/credential_scopes.yaml`:

```yaml
enabled: true
known_keys:
  - OPENAI_API_KEY
  - OPENAI_BASE_URL
  - OPENAI_ORGANIZATION
  - OPENAI_PROJECT
roles:
  backend:
    - OPENAI_API_KEY
    - OPENAI_PROJECT
```

### Supported models

The runner accepts any OpenAI model ID the SDK recognises.  The default
supported set has pricing rows in `src/bernstein/core/cost/cost.py`:

| Model | Input $/1M | Output $/1M | Default for |
|-------|-----------:|------------:|-------------|
| `gpt-5` | 2.50 | 15.00 | High-quality executors |
| `gpt-5-mini` | 0.50 | 2.50 | Adapter default |
| `o4` | 3.00 | 12.00 | Reasoning tasks |

Any other model works - Bernstein will fall back to the generic
`_model_cost` default if pricing is missing, and the model shows up
as an unpriced row in cost reports.

---

## Usage in plan.yaml

For single-model runs using `gpt-5-mini` or `gpt-5-mini-2025-08-07`, a
completion limit supplied through `max_tokens` is sent as
`max_completion_tokens` when a per-role `base_url` selects Chat Completions.
The standard Responses route continues to use `max_output_tokens`; other
custom-endpoint models retain `max_tokens`. Council candidates and judges
still send explicit completion limits as `max_tokens`, including GPT-5 mini
members on custom endpoints; the token-field mapping applies only to
single-model runs.

Set an output limit through `role_model_policy.<role>.max_tokens`, a mode
profile's `max_tokens`, or the per-spawn `mcp_config`. When none supplies a
limit, the adapter leaves it to the provider. `ModelConfig.max_tokens` is a
routing budget and is no longer used as an implicit output limit, including
its `200000` default. An explicitly configured output limit of `200000` is
still forwarded.

Mode-profile `temperature`, `top_p`, and `top_k` defaults are omitted for all
models, including custom aliases and council requests. Explicit per-role and
per-spawn sampling settings are forwarded to custom endpoints, even when
equal to a profile default; the provider validates those settings. Explicit
`top_k` travels in the SDK's `extra_body` so it reaches the endpoint instead
of being rejected as an unknown SDK argument. The standard
GPT-5 mini Responses route continues to omit `temperature` and `top_p` as in
[#6975](https://github.com/sipyourdrink-ltd/bernstein/pull/6975).

For this adapter, sampling values from a mode-profile YAML remain implicit
defaults even when the operator set them in that file. To send sampling
values explicitly, configure them per role or per spawn. A supplied
mode-profile `max_tokens` is retained as an output cap; mode profiles have no
default output cap. This distinction applies even when sampling values and
`max_tokens` come from the same profile file.

```yaml
stages:
  - name: implement
    steps:
      - title: "Add unit tests"
        role: qa
        cli: openai_agents
        model: gpt-5-mini
        effort: medium
```

The sandbox provider (`unix_local` | `docker` | `e2b` | `modal`, default
`unix_local`) is not a plan-step field. It is read from the per-spawn
`mcp_config["sandbox_provider"]` value.

---

## How the adapter works

```
bernstein spawner
    │
    ▼
python -m bernstein.adapters.openai_agents_runner --manifest <path>
    │
    ▼
agents.Agent(...) + agents.Runner.run_sync(...)
    │
    ▼
structured JSON events on stdout
    │
    ▼
Bernstein log tail + cost tracker
```

The runner script emits line-delimited JSON so the spawner can mix OpenAI
Agents events into the same log stream as Claude Code, Codex, etc.:

```jsonl
{"type": "start", "session_id": "oai-abc", "model": "gpt-5-mini"}
{"type": "tool_call", "name": "file_read", "args": {"path": "src/foo.py"}}
{"type": "tool_result", "name": "file_read", "output": "..."}
{"type": "usage", "input_tokens": 1234, "output_tokens": 567, "tool_calls": 3}
{"type": "completion", "status": "done", "summary": "Added 4 tests"}
```

---

## MCP bridging

MCP servers that Bernstein already manages - `bernstein` bridge,
user-configured servers - are passed through to the OpenAI Agents
runner via the manifest's `mcp_servers` key.  The runner forwards them
to `RunConfig` so the Agent can call into them **without** letting the
SDK spawn its own MCP child processes.  This avoids duplicate
connections, duplicate cost accounting, and ensures every tool call
still shows up in Bernstein's central audit log.

---

## Cost tracking

The runner emits a `usage` event before `completion`:

```json
{"type": "usage", "input_tokens": 1234, "output_tokens": 567, "tool_calls": 3}
```

Bernstein's cost tracker reads these events from
`.sdd/runtime/<session>.log` and records them in
`.sdd/runtime/cost/` using the `gpt-5` / `gpt-5-mini` / `o4` pricing rows.

---

## Rate-limit handling

The runner inspects exceptions raised from `Runner.run_sync` for the
usual OpenAI rate-limit signals (429, `RateLimitError`, `insufficient_quota`)
and exits with code `4`.  The adapter's `_probe_fast_exit` maps that
code onto Bernstein's existing back-off (`COST.rate_limit_cooldown_s`).

---

## Out of scope

* Sandbox provider selection is carried in the per-spawn `mcp_config`,
  not as a top-level Bernstein setting or a plan-step field.
* The runner records total tool-call count rather than per-tool
  latency.
