---
search:
  boost: 2
---

# Bernstein Configuration Reference

Bernstein configuration comes from three places:

1. `bernstein.yaml` (project seed/run config)
2. `.sdd/config.yaml` (workspace runtime defaults, created by `bernstein init`)
3. Environment variables (`BERNSTEIN_*`)

This document focuses on practical settings contributors actually use today.

All magic numbers, timeouts, and thresholds are centralized in `src/bernstein/core/defaults.py` and can be overridden via the `tuning:` section in `bernstein.yaml` or via environment variables.

---

## 1) Project config: `bernstein.yaml`

`bernstein.yaml` is the main run-time input. Typical keys include:

- `goal`
- `cells` (number of parallel work cells; work is decomposed from `goal`)
- `workspace`
- `role_model_policy`
- `local_endpoints`
- `storage`
- `notify` (webhook and desktop notifications), `smtp` (email)
- `network` (IP allowlist)
- `tuning` (override defaults from `core/defaults.py`)

Unknown top-level keys are ignored but logged: the parser emits a warning
naming the unrecognised key and, where possible, the closest known key
(for example `tasks` suggests `cells`). A typo such as `max_agnets` no
longer silently drops the setting; check the run log if a section seems
to have no effect.

Minimal example:

```yaml
goal: "Implement API auth and integration tests"

role_model_policy:
  backend:
    cli: qwen
    model: coder-model
    effort: high
  security:
    cli: gemini
    model: gemini-pro
    effort: high

# Internal LLM for orchestrator scheduling decisions (plan decomposition,
# cost estimation, auto-decompose). Accepts ANY supported adapter name.
internal_llm_provider: gemini
internal_llm_model: gemini-pro
```

### Run settings

| Setting | Type and default | Effect |
|---------|------------------|--------|
| `evolution_enabled` | Boolean, `true` in the seed parser | Controls the orchestrator's self-evolution loop. Full-schema validation disables it by default when `internal_llm_provider` is `none` and rejects explicit `true` in that case. |
| `judge_model`, `judge_provider` | Optional strings, both `null` | Override the janitor's LLM judge. Each unset field uses the janitor's own default. |
| `max_cost_per_agent` | Nonnegative USD amount, runtime default `0.0` | Limits spend per agent. `0` means unlimited. The full-schema default is `null`. |
| `cost_autopilot` | Boolean, `false` | With a positive run budget, enables automatic model downgrades starting at 80% of the budget by default. |
| `test_agent` | Mapping | `always_spawn` defaults to `false`, `model` to `sonnet`, and `trigger` to its supported value `on_task_complete`. |
| `orchestration.test_followup` | Boolean, `true` | Schedules one bounded test-authoring follow-up when the branch changes `src/` without changing `tests/`. `BERNSTEIN_TEST_FOLLOWUP` can override it. |
| `tier_adapters` | String-to-string mapping, `{}` | Sets adapter names for `edge`, `search`, `research`, and `sandbox` dispatch tiers. An explicit role or task adapter takes precedence. |
| `tenants` | List of mappings, `[]` | Each entry has a unique `id`, an optional scalar USD `budget`, and an optional `allowed_agents` list (`agents` is an alias). |
| `visual` | Optional mapping, `null` | Display defaults are `splash: true`, `crt_effects: true`, `scanlines: false`, and `splash_tier: auto`. The other splash tiers are `tier1`, `tier2`, and `tier3`. |

See [Cost envelopes](cost-envelopes.md) for `cost.envelopes`.

When the terminal is too narrow for the goal preview, Bernstein prints no
goal text instead of wrapping the tail of a long goal into extra rows.

### Model fallback

`model_fallback` is an optional mapping for fallback after provider errors.

| Field | Type | Default |
|-------|------|---------|
| `fallback_chain` | Ordered list of model names | `[]` |
| `strike_limit` | Positive integer | `3` |
| `include_timeouts` | Boolean | `true` |
| `trigger_codes` | List of HTTP status codes | `[429, 503, 529]` |

### Full-schema validation

`config_version` is an integer used by full-schema migrations. The current
version and default are both `1`. Full validation also declares `auto_decompose`
(boolean, default `true` with an enabled internal provider), `auto_merge`
(boolean, default `true`), and optional `role_config`, `remote`, `agency`, and
`arch_conformance` mappings. These declarations describe the Pydantic model.
The run seed parser has a separate set of settings. For example, the
orchestrator resolves `auto_merge` from its runtime run configuration.

### `internal_llm_provider` - Orchestrator scheduling model

The orchestrator uses a lightweight LLM for internal decisions: task decomposition, cost estimation, difficulty scoring, and plan optimization. This is **not** the agent - it's the scheduler's brain.

Any registered adapter CLI can serve as the internal LLM provider:

| Provider | Model example | Notes |
|----------|---------------|-------|
| `gemini` | `gemini-pro` | Free tier, 1M context, strong reasoning |
| `qwen` | `coder-model` | Free via Qwen OAuth, good for coding tasks |
| `claude` | `claude-sonnet-4-6` | Strongest reasoning, requires Claude Code CLI |
| `codex` | `gpt-5-mini` | OpenAI models via Codex CLI |
| `ollama` | `deepseek-r1:70b` | Fully local, no API calls |
| `goose` | `claude-sonnet-4-6` | Block's Goose CLI |
| `aider` | `claude-sonnet-4-6` | Aider CLI (any provider backend) |
| `openrouter` | `nvidia/nemotron-3-super-120b-a12b` | API-based, requires `OPENROUTER_API_KEY` |

Set via `bernstein.yaml`:
```yaml
internal_llm_provider: gemini          # adapter name
internal_llm_model: gemini-pro  # model passed to the CLI
```

Or via environment:
```bash
export BERNSTEIN_INTERNAL_LLM_PROVIDER=qwen
export BERNSTEIN_INTERNAL_LLM_MODEL=coder-model
```

A CLI provider answers one prompt and is not an agent. It starts in an empty
temporary directory, so it picks up no project settings, instruction files or
`.env` from where it runs, and it gets a filtered environment. The common
sign-in, endpoint, proxy and certificate variables of the CLI are passed, not
every variable it knows; name any other one it needs, key or not, in
`BERNSTEIN_ALLOWED_API_KEY_ENVS` (comma separated). It runs without
auto-approval. `claude` gets no built-in tools and no MCP servers, `gemini` a
policy that denies every tool, `qwen` no tool calls, and `aider` runs in ask
mode; what stays for `codex` and `goose` is listed below.

The prompt holds text from tasks and diffs. `claude` expands a file named there
as `@path`; this is turned off from CLI 2.1.299. Older versions still expand
it, before 2.1.257 also for files outside the working directories, which include
any your own settings add. `codex` has its shell, web search, goals,
`request_user_input` and the other feature flags Bernstein names switched off,
but can still offer `apply_patch` (in a read-only sandbox) and `tool_search`, and
starts the MCP servers of your own `config.toml`. `gemini` still starts your own hooks, extensions and
MCP servers (every tool call is denied), `goose` is only set to chat mode, and a
CLI not listed in the table gets the directory and the environment only.

### `role_model_policy` - Per-role agent configuration

Each role can use a different CLI adapter and model:

```yaml
role_model_policy:
  manager:
    cli: qwen           # which CLI agent to spawn
    model: coder-model   # model name passed to that CLI
    effort: max          # controls max_turns and budget
  backend:
    cli: gemini
    model: gemini-pro
    effort: high
  docs:
    cli: claude
    model: sonnet
    effort: medium
```

When `cli: auto` is set at the top level, the orchestrator picks the best available adapter per role based on the `role_model_policy`. When a specific `cli:` is set per role, that adapter is used exclusively for that role.

A per-role `cli:` accepts any adapter registry name that `bernstein adapters list` reports - `ollama`, `aider`, `opencode` and the rest, not only the handful that also answer to a provider alias. The value is resolved by name; a `cli:` that names no registered adapter refuses the spawn and lists the adapters that would have worked, instead of quietly running the role on the run-level adapter.

The checks before `bernstein run` and the refused spawn both ask about the adapter
with the closest name when there is one, so `cli: clade` is answered with
`Did you mean 'claude'?`.

Starting a run logs a warning when a role name in `team`, `role_model_policy` or the
team manifest looks like a misspelling of a known one, and names the likely intended
role. Known are the built-in roles, the roles of the downloaded Agency catalog, and
every role with a `system_prompt.md` or `SKILL.md` in the project's templates,
whatever that file holds. The warning changes nothing: a custom role name is kept, and a name
that resembles no known one is not reported. It is logged once, and only for a seed
that loads. Role names are not checked when reading the templates, the Agency catalog
or the installed packages fails, or when roles can also come from `agent_catalog`, a
`generic` entry in `catalogs` or an installed skill plugin. Model names are not
checked.

Within a role, file-affinity batching respects conflicting per-task `cli`,
`model`, and preferred-agent hints. A task with no routing hint that touches
files from two groups cannot combine those groups when their explicit hints
conflict. Compatible groups can still share a batch up to `max_tasks_per_agent`.

`max_tokens` is an optional positive integer for the role's token ceiling.
Endpoint and credential settings are documented in the
[adapter capability contract](../adapters/capability_contract.md).

For a role that uses the OpenAI Agents runner, `council` can run independent
candidates and synthesize their output with a judge. Set a nonempty
`candidates` list and a `judge` mapping. Each entry has a `model` string and
optional `base_url` and `api_key_env` strings. `timeout` is a positive number
of seconds and defaults to `60`.

The Pydantic role-policy model also declares `temperature` and `top_p`
(optional numbers), `top_k` (optional integer), and `extra_params` (mapping,
default `{}`). The run seed parser accepts `max_tokens` from this group.
See the adapter capability contract for sampling through mode profiles.

### Escalation ladder (opt-in)

`role_model_policy.<role>.ladder` declares an ordered, evidence-gated
escalation ladder (issue #4855). Unset preserves today's behaviour.
`fallback_model` is deprecated sugar for a two-step ladder. See
[escalation ladder](escalation-ladder.md).

### `catalogs` - External agent catalog sources

Point the orchestrator at local directories of agent definitions - a
generic YAML/SKILL.md catalog, or a Claude Code plugin-layout tree
(`.claude-plugin/marketplace.json`, `plugins/<name>/agents/*.md`,
`.claude/agents/*.md`):

```yaml
catalogs:
  - name: local-specialists
    type: plugin           # "agency" | "generic" | "plugin"
    path: ./agent-catalog   # directory root for generic/plugin types
    priority: 60            # higher priority is preferred on role conflicts
```

Full schema, the `source_kind` field for `file`/`directory` sources, and
how a match changes a spawned prompt: see
[agent catalogs](agent-catalogs.md). The run catalog loader defaults `type`
to `agency` and `priority` to `50`. The Pydantic `CatalogEntry` default for
`priority` is `100`. The `60` in the example sets an explicit priority.
`agent_catalog` is a legacy optional path to a single Agency catalog.

### Quality gates in a run seed

In `bernstein.yaml`, the run seed parser reads these `quality_gates` settings
into `QualityGatesConfig`. The defaults apply when a
`quality_gates` mapping omits the corresponding key.

| Key | YAML type | Runtime default |
| --- | --- | --- |
| `mutation_testing` | Boolean | `false` |
| `mutation_command` | String | `"uv run mutmut run"` |
| `mutation_threshold` | Number (minimum mutation score as a fraction) | `0.50` |
| `mutation_timeout_s` | Integer (seconds) | `600` |
| `large_file_check` | Boolean | `false` |
| `large_file_threshold` | Integer (lines) | `500` |
| `migration_reversibility_check` | Boolean | `false` |
| `test_expansion` | Boolean | `false` |
| `env_passthrough` | List of environment variable names | `[]` |

For example, this seed enables the large-file and mutation gates, warns on
changed files longer than 400 lines, and sets the minimum mutation score to 75%.

```yaml
goal: Check changed files
quality_gates:
  large_file_check: true
  large_file_threshold: 400
  mutation_testing: true
  mutation_threshold: 0.75
```

Gate commands run with a filtered environment. `env_passthrough` names the
extra variables they receive; Bernstein's own credentials are withheld even when
listed. See [environment of gate commands](../architecture/quality-pipeline.md#environment-of-gate-commands).

`intent_verification` is a nested mapping. Its defaults are shown below.
Set `enabled: true` inside this mapping to enable the intent check.

```yaml
goal: Configure intent verification
quality_gates:
  intent_verification:
    enabled: false
    model: "google/gemini-3.5-flash-lite"
    provider: "openrouter"
    max_diff_chars: 8000
    max_tokens: 256
    block_on_no: true
    block_on_partial: false
    fork_from_context: null
```

When the model cannot be reached or its reply cannot be read, the gate is
`inconclusive`. It then blocks if the gate is required and `block_on_no` or
`block_on_partial` is on.

The seed parser checks the types before a run starts. For example, each of
`mutation_timeout_s: true`, `test_expansion: 1` and `intent_verification: true`
under `quality_gates` raises a `SeedError` naming the field. See the
[quality pipeline](../architecture/quality-pipeline.md) for the conditions
under which each gate runs.

---

### 1.1) Run overrides: the untracked overlay

`bernstein.yaml` is a tracked file. A run never writes it.

Overrides that belong to one run - a pinned `role_model_policy`, a different
`internal_llm_provider`, a quality-gate switch - go to an **overlay** that
lives outside the work tree, and configuration loading merges the overlay over
the committed file.

Precedence, lowest first:

| Layer | Where |
|---|---|
| 1. committed configuration | `bernstein.yaml` in the work tree |
| 2. overlay | `$BERNSTEIN_CONFIG_OVERLAY`, else `<git-dir>/bernstein/run-overlay.yaml` |
| 3. inline override | `$BERNSTEIN_CONFIG_OVERRIDE` (a YAML or JSON mapping) |
| 4. explicit CLI flags | `--model`, `--cli`, ... applied after the merge |

Nested sections merge key by key, so overriding one role's model leaves the
other roles at their committed values. Scalars and lists replace wholesale.

```bash
# one knob, no file
BERNSTEIN_CONFIG_OVERRIDE='{max_agents: 8}' bernstein run

# a sandbox supplying its own overlay outside a read-only work tree
BERNSTEIN_CONFIG_OVERLAY=/run/bernstein/overlay.yaml bernstein run
```

With no overlay and neither variable set, the merge is the identity: a setup
that edits `bernstein.yaml` directly behaves exactly as it always has.

#### Pre-merge layer validation

Before the merge, each overlay and inline layer is validated against the
Pydantic schemas in `config_schema.py`. An invalid value — wrong type, out of
range, unrecognised enum variant — raises `LayerValidationError` naming the
offending layer and source path, so the operator sees *which* layer introduced
the bad value rather than getting a generic post-merge error. Missing fields
are allowed because partial overlays are expected to supply only the keys they
override; the base config supplies the rest.

Two consequences worth knowing:

- The default overlay is inside `.git/`, so `git status` never reports it and
  `git commit -a` cannot carry it. An overlay path pointed *inside* the work
  tree is refused rather than written.
- The orchestrator's config hot-reload watches the newest mtime across both
  layers, so an overlay write is picked up on the next tick.

The runtime gate and the Pydantic schema have separate defaults:

| Field | Runtime gate | Pydantic model |
|-------|--------------|----------------|
| `quality_gates.lint` | `true` | `false` |
| `quality_gates.test_command` | `uv run python scripts/run_tests.py -x` | `pytest tests/ -x -q` |
| `quality_gates.type_check_command` | `pyright` | `pyright .` |

Partial overlay validation retains explicitly supplied settings. It leaves
omitted fields to the other layers and the runtime defaults. The Pydantic
model also declares `verify_citations` and `verify_citations_offline`
(booleans, both `false`) and `verify_citations_allowed_hosts` (optional list
of strings, default `null`). These are schema fields without a corresponding
run quality-gate setting.

#### The one in-tree exemption: `.claude/mcp.json`

Claude Code reads its MCP bridge manifest from `<workdir>/.claude/mcp.json`
and takes no argument pointing elsewhere, so that file has to be written
inside the work tree. It is registered in the repository's `info/exclude` for
the run instead, which keeps a broad `git add -A` from staging it.
`info/exclude` is used rather than `.gitignore` because `.gitignore` is itself
a tracked file.

Git ignore rules only apply to untracked paths. If a project already tracks
`.claude/mcp.json`, the exclude has no effect on it and the `run_config`
quality gate below is what stops the change.

#### The `run_config` gate

`run_config` is a required quality gate, on by default. It fails any change
whose diff touches a run-configuration path - `bernstein.yaml`,
`bernstein.yml`, `.bernstein/bernstein.yaml`, `.bernstein/bernstein.yml`,
`.mcp.json`, `.claude/mcp.json` - and names the offending file. The same path
set backs the default-branch merge guard and the per-worktree local excludes,
so the three cannot drift apart.

Turn it off for a project that genuinely keeps one of those paths as a
deliverable:

```yaml
quality_gates:
  run_config: false
```

---

## 2) Workspace runtime defaults: `.sdd/config.yaml`

Created by:

```bash
bernstein init
```

Typical defaults:

- server port
- max workers/agents
- default model/effort

This file is local runtime state; `bernstein.yaml` remains the portable project config.

---

## 3) Environment variables

Environment variables are useful in CI and automation. Common variables:

| Variable | Purpose |
|---|---|
| `BERNSTEIN_BIND_HOST` | Server bind address (default `127.0.0.1`) |
| `BERNSTEIN_PORT` | Server port (default `8052`) |
| `BERNSTEIN_STORAGE_BACKEND` | Storage backend (`memory`, `postgres`, `redis`) |
| `BERNSTEIN_DATABASE_URL` | PostgreSQL DSN for `postgres`/`redis` backends |
| `BERNSTEIN_REDIS_URL` | Redis URL for distributed locking backend |
| `BERNSTEIN_CONFIG_OVERLAY` | Path to the run-configuration overlay (see §1.1). Must be outside the work tree. |
| `BERNSTEIN_CONFIG_OVERRIDE` | Inline override mapping (YAML or JSON) merged above the overlay (see §1.1). |
| `BERNSTEIN_SKIP_GATES` | Skip selected quality gates |
| `BERNSTEIN_SKIP_GATE_REASON` | Audit reason when gates are skipped |
| `BERNSTEIN_WORKFLOW` | Workflow mode override |
| `BERNSTEIN_ROUTING` | Routing policy override |
| `BERNSTEIN_COMPLIANCE` | Compliance preset override |
| `BERNSTEIN_QUIET` | Quiet mode (reduced terminal output) |
| `BERNSTEIN_AUDIT` | Enable extra audit behavior in run flow |
| `BERNSTEIN_STALL_THRESHOLD_S` | Override the manager-stall deadline (see §4.2 below). Takes precedence over the `tuning.orchestrator.stalled_manager_threshold_s` yaml key. |
| `BERNSTEIN_MAX_TURNS` | Override the SDK turn ceiling for the openai_agents runner (see §4.1). Takes precedence over `tuning.agent.max_turns`. |
| `BERNSTEIN_COMPLETION_CHECKS` | Operator-owned JSON object mapping executable completion check IDs to argv arrays. For example, `{"unit":["pytest","-q","tests/unit"]}`. A task declares `{"type":"test_passes","value":"unit"}`. Unknown IDs are rejected at API admission and fail during verification if already stored. |
| `BERNSTEIN_COMPLETION_CHECK_IMAGE` | Installed Docker or Podman image containing the approved test tools. Checks run without network access, with a read-only task checkout and writable `/tmp`. Missing isolation fails the signal. |
| `BERNSTEIN_SIGNAL_TIMEOUT_S` | Timeout in seconds for each janitor `test_passes` completion signal. **Default `120`.** Read at each check; integer values below `1` are clamped to `1`, and invalid values fall back to `120`. For example, set `BERNSTEIN_SIGNAL_TIMEOUT_S=300` in the orchestrator environment for a slower check. Timeout logs include the effective limit. Prefer fast signals scoped to the package or files changed by the task over project-wide gates. |
| `BERNSTEIN_JANITOR_FUZZY_PATHS` | Opt-in fuzzy matching for `path_exists` completion signals. **Default `0` (off)**: exact-path matching is unchanged - the check means exactly the path written in the plan. Set to `1` to enable a fuzzy fallback on a literal miss: a pattern derived from the basename (`**/<stem>*<suffix>`) so a manager-guessed path (e.g. `packages/db/test/foo.test.ts`) can match a worker's repo-idiomatic path (e.g. `packages/db/src/__tests__/foo.test.ts`). A fuzzy match logs a WARNING naming the matched path. Explicit glob syntax written in the criterion itself (`*`, `?`, `[`) is always honored, regardless of this flag. See [TROUBLESHOOTING.md #21](TROUBLESHOOTING.md#21-janitor-path_exists-fails-on-a-correctly-placed-file-acceptance-path-mismatch). |
| `BERNSTEIN_JANITOR_REOPEN_MAX` | Max janitor-reopen cycles per task before a janitor-FAILed task is permanently failed instead of reopened under the same id. **Default `2`.** A non-numeric value logs a warning and falls back to the default; negative values are clamped to `0` (fail immediately, never reopen). |
| `BERNSTEIN_QUIESCENCE_SETTLE_S` | Settle delay (seconds) the orchestrator waits after a tick reaches quiescence (all tasks terminal) before the re-check that decides whether to self-stop. **Default `2.0`.** Set `0` to skip the settle sleep entirely (used by tests to avoid a real per-tick delay). |
| `BERNSTEIN_STALLED_RUN_GRACE_S` | Seconds the task-state fingerprint must stay unchanged before a quiescent run that produced zero terminal tasks is stopped (see §4.3 below). **Default `1800.0`.** Takes precedence over `tuning.orchestrator.stalled_run_grace_s`. |
| `BERNSTEIN_STALLED_RUN_TICKS` | Consecutive no-progress quiescent ticks required alongside the grace window before that run is stopped (see §4.3). **Default `10`.** Takes precedence over `tuning.orchestrator.stalled_run_ticks`. |
| `BERNSTEIN_RUN_COMMAND_DEDUPE_WINDOW_S` | Dedupe window (seconds) for the `run_command` builtin: an identical command (same hash) still in flight or finished within this window reuses the original's result instead of re-executing. **Default `2.0`.** Set `0` to disable the dedupe guard entirely. |
| `BERNSTEIN_OPENAI_AGENTS_TOOL_SOURCE` | Operator lever for the `openai_agents` runner's tool source. Set to `builtin` to make every spawn use the runner's workdir-sandboxed builtin tools (`read_file`/`write_file`/`list_dir`/`run_command`) even when the per-spawn `mcp_config` carries no `tool_source` key. An explicit `mcp_config["tool_source"]` value always wins over this env var. Unset by default. |

---

## 4) Tunable defaults: `core/defaults.py`

All magic numbers live in `src/bernstein/core/defaults.py` as typed dataclasses. Override at runtime via the `tuning:` section in `bernstein.yaml`:

```yaml
tuning:
  orchestrator:
    tick_interval_s: 5.0    # default 3.0 (ORCHESTRATOR.tick_interval_s in core/defaults.py)
    drain_timeout_s: 120.0
    stale_claim_timeout_s: 1800.0
    stalled_manager_threshold_s: 300.0
    max_agent_runtime_s: 5400.0
  spawn:
    spawn_backoff_base_s: 60.0
  agent:
    max_turns: 200
  slo:
    error_budget_min_failures: 10
```

`stale_claim_timeout_s` counts from the end of the agent's runtime budget, so a
live agent keeps its claim for as long as it may run: 15, 30 or 60 minutes by task
scope, 120 for XL work, or `max_agent_runtime_s` when that is raised. A claim held
by a dead agent is released on the next check, without this wait.

Key default groups:

| Group | Examples |
|-------|---------|
| `OrchestratorDefaults` | `tick_interval_s`, `drain_timeout_s`, `max_consecutive_failures`, `stale_claim_timeout_s`, `stalled_manager_threshold_s`, `max_agent_runtime_s`, `stalled_run_grace_s`, `stalled_run_ticks`, `max_dead_agents_kept` (default `20`) |
| `SpawnDefaults` | `spawn_backoff_base_s`, `spawn_backoff_max_s`, `max_spawn_failures` |
| `TaskDefaults` | Retry limits, deadline windows |
| `AgentDefaults` | Heartbeat intervals, `max_turns` |
| `MemoryChainDefaults` | `default_scope` (`user`/`agent`/`run`/`app`), `retention_days` (reporting horizon only; the append-only chain is always retained in full) |
| `SLODefaults` | `error_budget_min_failures` |

Other accepted `tuning` groups are `action_cache`, `approval`, `best_of_n`,
`catalog`, `compaction`, `cost`, `gate`, `janitor`, `lineage`, `mcp_tool_search`,
`parallelism`, `phase_pipeline`, `plan`, `protocol`, `rework_ledger`,
`schema_retry`, `security`, `token`, and `trigger`. Field names, types, and
defaults are defined in the corresponding dataclasses in
`src/bernstein/core/defaults.py`.

### 4.1) Agent run-length limits (SDK turns, error budget, wall-clock)

Three previously-hardcoded ceilings on the `openai_agents` adapter path are
now tunable, with defaults unchanged so nothing breaks for existing users:

- **`max_turns`** (`AgentDefaults.max_turns`, default `30`) - forwarded to
  the OpenAI Agents SDK's `Runner.run_sync(..., max_turns=...)`. The runner
  forwards `max_turns=30` by default; set `tuning.agent.max_turns` to `None`
  to omit the kwarg and fall back to the SDK's own default (`10`).
  A task that legitimately needs more turns
  before `MaxTurnsExceeded` (large-repo investigation, multi-file
  refactors) can raise this via `tuning.agent.max_turns: 200` or the
  `BERNSTEIN_MAX_TURNS` env var (checked first). `BERNSTEIN_MAX_TURNS` must
  parse as a positive integer - `0`, a negative value, or a non-numeric
  string is rejected with a warning and falls through to
  `tuning.agent.max_turns`/the SDK default, rather than being forwarded to
  `Runner.run_sync` where it would fail every run on the first turn.
- **`error_budget_min_failures`** (`SLODefaults.error_budget_min_failures`,
  default `3`) - the floor `ErrorBudget.budget_total` never goes below,
  even when `total_tasks * (1 - slo_target)` rounds lower. Raise it via
  `tuning.slo.error_budget_min_failures` when a run's early failures are
  infra-death retries (rate limits, transient auth) that shouldn't trip
  `IncidentManager`'s auto-pause. A negative override is clamped to `0`
  rather than being allowed to suppress the SLO-target-derived budget.
- **`max_agent_runtime_s`** (`OrchestratorDefaults.max_agent_runtime_s`,
  default `1800`) - an upward-only floor for the scope-based starting
  wall-clock deadline. At the default (or any lower value), the existing
  buckets remain small=`900`, medium=`1800`, large=`3600`, XL=`7200` seconds.
  Raising the value above `1800` lifts only shorter buckets: for example,
  `max_agent_runtime_s: 5400` makes small/medium/large start at `5400` while
  XL remains `7200`. Lower values do **not** provide an early-kill override.
  The lifecycle reaper can still self-extend a heartbeating agent by 600s per
  cycle up to its 5400s extension ceiling; that ceiling does not shorten an
  already-longer initial scope/XL deadline or configured floor.

See `defaults.py` for the full list of parameters and their default values.

### 4.2) Manager-stall deadline

`core/orchestration/stalled_manager.py` aborts a run when the manager agent
has been alive for `stalled_manager_threshold_s` (default `170.0`) with zero
child tasks posted to the task server. On a larger codebase, or a goal whose
acceptance criteria demand root-cause investigation before decomposition, the
manager can legitimately need longer than that before its first `POST /tasks`
call. Raise the deadline via either:

```yaml
tuning:
  orchestrator:
    stalled_manager_threshold_s: 900.0
```

or the `BERNSTEIN_STALL_THRESHOLD_S` env var (checked first, so it overrides
the yaml value for a single run without editing `bernstein.yaml`). Precedence:
env var > yaml `tuning.orchestrator.stalled_manager_threshold_s` > the
`170.0` default. Each tier must resolve to a positive, finite number of
seconds - an unparseable, zero, negative, `nan`, or `inf` value at a given
tier is rejected with a warning and falls through to the next tier, rather
than silently disabling the watchdog (fires on turn one) or making it a
permanent no-op.

If the resolved threshold reaches or exceeds `AGENT.idle_log_age_threshold_s`
(`180.0` by default - a separate, currently-unwired idle-agent watchdog), a
warning is logged, since that watchdog would race the stalled-manager
diagnostic if it is ever wired into the tick loop. This check runs for the
env var, yaml, and default resolution paths alike, so raising the threshold
via `BERNSTEIN_STALL_THRESHOLD_S` - the primary way an operator raises it -
surfaces the warning too. The resolution (and this check) happens once per
orchestrator instance, not on every tick.

### 4.3) Zero-terminal run backstop

The orchestrator's ordinary self-stop fires when a tick reaches quiescence
(`open_tasks == active_agents == 0`) **and** at least one task has reached
`done`, `failed` or `closed`. That gate is what stops tick #1 of a fresh run being read
as "the run finished". It also means a run that reaches quiescence having
finished *nothing* has no exit at all: it idles until the container is torn
down, and reports the run as healthy.

`core/orchestration/run_stall.py` supplies the missing terminal state. It
stops the run only when every one of the following holds:

- the tick is quiescent with zero `done`, `failed` and `closed` tasks;
- at least one task is declared and at least one is actively unfinished
  (`open`, `claimed`, `in_progress`, `orphaned`) - an empty backlog is the
  pre-ingest startup window, and tasks that are only parked (`planned`,
  `suspended`, `pending_approval`, `blocked`, `waiting_for_subtasks`) are
  waiting by design;
- no task is deferred by retry backoff (an `open` task with a future
  `created_at`), since that work is still scheduled to arrive;
- the `(task_id, status)` fingerprint of the whole task set has been
  unchanged for `stalled_run_grace_s` (default `1800.0`); and
- that same fingerprint has been observed on at least `stalled_run_ticks`
  (default `10`) consecutive qualifying ticks, so a single wall-clock jump
  cannot end a run on its own.

An active hold (`POST /orchestrator/holds`) suppresses the stop exactly as it
suppresses the ordinary self-stop.

On a confirmed stall the unfinished tasks are marked failed with an explicit
reason, the final retrospective is regenerated, and the run stops. The report
therefore states that the goal was not met rather than tallying `0/0` and
reading healthy.

```yaml
tuning:
  orchestrator:
    stalled_run_grace_s: 3600.0
    stalled_run_ticks: 20
```

or the `BERNSTEIN_STALLED_RUN_GRACE_S` / `BERNSTEIN_STALLED_RUN_TICKS` env
vars, which are checked first.

The `1800.0` default is positioned against two fixed points rather than
picked round. It sits **above** `stale_claim_timeout_s` (`900.0`) so the
stale-claim release always gets its chance first - that path produces a real
failed task carrying its own reason, which is a strictly more informative
outcome - and **below** the CLI's default wait for run completion (`3600`)
so a synchronous `bernstein run` observes a genuine terminal state instead of
timing out against a still-idling orchestrator. Raising it past the CLI wait
reintroduces the second symptom.

---

## Storage backends

Bernstein supports:

- `memory` (default, JSONL persistence)
- `postgres`
- `redis` (Postgres + Redis locking topology)

`bernstein.yaml` example:

```yaml
storage:
  backend: redis
  database_url: postgresql://user:pass@localhost/bernstein
  redis_url: redis://localhost:6379
```

You can validate effective connectivity with:

```bash
bernstein doctor
```

---

## Telemetry and metrics

- Prometheus metrics are exposed via `GET /metrics` on the server.
- OTLP endpoint wiring exists via telemetry configuration in the core config model.

Treat telemetry as configurable: enabled only when endpoint/settings are provided.

On Windows, `prometheus_client` is imported with a timeout because it can hang
there; if it does not finish in time, metrics are disabled for that process and
`/metrics` returns an empty body. `BERNSTEIN_PROMETHEUS_IMPORT_TIMEOUT` sets that
budget in seconds (default `3.0`). Raise it on a machine slow enough that metrics
disable themselves on every start. It has no effect on other platforms, where the
import is not timed.

---

## Notifications

Set `notify.webhook` to an optional URL string. `on_complete` and
`on_failure` default to `true`; `desktop` defaults to `false`.

For run email delivery, use a separate top-level `smtp` mapping. `host` is a
required string and `port` is a required integer. `username`, `password`, and
`from_address` default to empty strings. `to_addresses` defaults to an empty
list of strings. The driver-specific `email_smtp` sink in the
[Notifications guide](notifications.md#email_smtp) uses its own fields and
port default.

---

## Network and safety controls

Configuration surface includes:

- IP allowlist (`network.allowed_ips`)
- role/model routing policy
- quality-gate controls
- audit controls

For security-sensitive deployments, prefer explicit config in `bernstein.yaml` over implicit defaults.

---

### CORS

`cors` accepts a mapping or boolean. `true` uses the default configuration.
Omitting `cors` or setting it to `false` leaves the server's localhost defaults
in place. The mapping accepts the following fields:

| Field | Type | Default |
|-------|------|---------|
| `allowed_origins` | List of strings | `http://localhost:*`, `http://127.0.0.1:*` |
| `allow_methods` | List of strings | `GET`, `POST`, `PUT`, `PATCH`, `DELETE`, `OPTIONS` |
| `allow_headers` | List of strings | `["*"]` |
| `allow_credentials` | Boolean | `true` |
| `max_age` | Nonnegative integer, seconds | `600` |

### MCP manifest signing

Set `mcp.signing_mode` to `warn` (default), `strict`, or `off`.
`BERNSTEIN_MCP_SIGNING_MODE` overrides it at runtime. See
[MCP signing](../security/mcp-signing.md) for behavior and evidence.

## Bootstrap and merge safety

### GitHub backlog auto-sync (opt-in, off by default)

At bootstrap, Bernstein can pull open GitHub issues into `.sdd/backlog/open/`
before task scoping. This is **opt-in and off by default** so it cannot
silently fill the backlog and displace a seeded goal.

Enable it in `bernstein.yaml`:

```yaml
github:
  sync_backlog: true   # default: false
```

Or override at runtime (wins over the config value):

```bash
BERNSTEIN_SYNC_GITHUB_BACKLOG=1   # truthy enables; falsy (0/false/off) disables
```

When disabled (the default), no issues are synced.

### Goal-vs-backlog precedence

When a run starts, the planning source is chosen in this order:

1. **Prior session** - resume and skip re-planning.
2. **Non-empty backlog** - run the backlog tasks.
3. **Seed goal** - inject the manager/worker task from `goal`.

So a **non-empty backlog takes precedence over the seed goal**. This is kept
for back-compat with backlog-driven runs, but Bernstein now prints a LOUD
warning when a seeded goal is skipped because the backlog is non-empty. To run
the goal instead:

- start from an empty backlog (clear `.sdd/backlog/open/`), or
- narrow the run with the `BERNSTEIN_TASK_FILTER` sentinel so no backlog task
  matches.

### Default-branch merge guard

Agent worktree work is merged into whatever branch is checked out at the repo
root. Bernstein **refuses to merge or push agent work onto the repository's
default (protected) branch** (`main`/`master`, resolved via `origin/HEAD` with
a `init.defaultBranch` fallback). The refusal is recorded to
`.sdd/runtime/refused_merges.jsonl` and the merge is reported as failed rather
than silently landing unreviewed commits on the trunk.

`bernstein run` also checks this **before spawning any agent**: when the
default branch is checked out and the override below is unset, the run aborts
immediately instead of letting every agent work and then discarding the
result at merge time. Modes that never merge back (`--dry-run`,
`--plan-only`) are unaffected. If a refusal still happens mid-run, it is
printed in the end-of-run summary and the run health verdict is downgraded to
UNHEALTHY.

The same journal also records merges refused by the merge gates (quality
gates, file scope, blast radius), each under its own code with the gate's
explanation in a `detail` field. The end-of-run summary prints those
separately, one line per agent branch with its code and detail, because the
override below does not lift them: fix what the gate reports and re-run the
task.

Check out a non-default branch before merging, or opt in explicitly:

```bash
BERNSTEIN_ALLOW_MERGE_TO_DEFAULT_BRANCH=1
```

### Local-only merge-backs

By default a successful merge-back is followed by a push of the merged branch
to `origin`, and a push that fails is queued in
`.sdd/runtime/pending_pushes.jsonl` for a later retry. To keep merged work on
the machine, set:

```bash
BERNSTEIN_LOCAL_ONLY=1
```

Accepted values are `1`, `true`, `yes`, `on`, `enable` and `enabled`
(case-insensitive); anything else, or unset, keeps pushing. When it is set:

- the merge into the checked-out branch still happens;
- the push after it is skipped outright, so there is no fetch, rebase or push
  to the remote for that merge;
- the pending-push retry queue is not drained, and is left intact on disk, so
  unsetting the flag resumes those retries.

Clearing the flag publishes the backlog. The first merge-back after it is
unset runs `git push <remote> <branch>`, and that push sends every merge made
on the branch while the flag was set, not just the new one.

`BERNSTEIN_LOCAL_ONLY` leaves evolve mode's push to `main` and worktree
salvage unchanged. By default, cleanup tries to push a dirty worktree's
`salvage/<id>` branch to `origin`, unless the branch changes
[protected files](security-and-identity.md#protected-files). Python callers can pass
`salvage_push=False` to `WorktreeManager` or `push=False` to `salvage_worktree`
to skip that push while retaining the local recovery branch and filesystem
patch.

---

## Always-allow rules (`.bernstein/always_allow.yaml`)

Always-allow rules short-circuit approval prompts when a tool invocation matches a known-safe signature. For example, allowing `grep` on `src/*` paths while still asking or denying `grep` on `/etc`.

**Precedence:** Always-allow rules take **highest precedence** - a match overrides any ASK or DENY from other guardrails. `IMMUNE` and `SAFETY` decisions (e.g. secret detection, immune-path enforcement) are **never** overridden.

### Rule schema

```yaml
# .bernstein/always_allow.yaml
- id: safe-grep-src           # unique kebab-case ID
  tool: grep                  # tool name to match (case-insensitive)
  input_pattern: "src/.*"     # regex (if contains .* or ^ or $) or glob
  input_field: path           # which arg to match against (default: path)
  content_patterns:           # optional: ALL must be present in full_content
    - "--include=*.py"
    - "--recursive"
  description: "Recursive Python grep on src/ only"
```

Alternatively, embed under an `always_allow:` key in `.bernstein/rules.yaml`.

### Pattern syntax

| Pattern | Interpreted as |
|---------|----------------|
| `src/.*` | Regex (contains `.*`) |
| `^tests/` | Regex (anchored) |
| `tests/*` | Glob |

### `content_patterns`

When `content_patterns` is specified, **all** listed strings must appear in the full tool invocation content for the rule to fire. This enables narrower constraints, e.g. allowing `grep` only when both `--include=*.py` and the path are present.

### Precedence summary

```
IMMUNE / SAFETY   - never overridden (secrets, immune paths)
ALWAYS-ALLOW      - overrides ASK and DENY when a rule matches
DENY              - blocks by rule
ASK               - prompts user
ALLOW             - default pass-through
```

---

## Runtime bridges

Bernstein's production bridge configuration lives in `bernstein.yaml`.
The supported runtime bridge surface is:

```yaml
bridges:
  openclaw:
    enabled: true
    url: wss://gateway.openclaw.ai/ws
    api_key: ${OPENCLAW_API_KEY}
    agent_id: bernstein-shared-workspace
    workspace_mode: shared_workspace
    fallback_to_local: true
    connect_timeout_s: 10
    request_timeout_s: 30.0
    session_prefix: bernstein-
    max_log_bytes: 1048576
    model_override: null
```

`bridges.openclaw` is opt-in and intended for `shared_workspace` deployments
only. Bernstein remains the scheduler, verification owner, and merge owner;
OpenClaw executes against the same repository or shared filesystem that
Bernstein can inspect locally.

Field reference:

| Field | Meaning |
|---|---|
| `enabled` | Turn the bridge on for orchestration runs |
| `url` | OpenClaw Gateway WebSocket URL (`ws://` or `wss://`) |
| `api_key` | Gateway API key; `${VAR}` environment substitution is supported |
| `agent_id` | OpenClaw agent identifier to target |
| `workspace_mode` | Must be `shared_workspace` in the current implementation |
| `fallback_to_local` | Allow local CLI fallback only if bridge spawn fails before remote acceptance |
| `connect_timeout_s` | Gateway connect/auth timeout |
| `request_timeout_s` | Per-run wait timeout used by the bridge client |
| `session_prefix` | Prefix for Bernstein-owned remote session keys |
| `max_log_bytes` | Maximum log bytes returned by bridge log reads |
| `model_override` | Optional model pin forwarded to the bridge request |

### Notes on older bridge docs

Older notes that mention `.bernstein/config.toml`, bridge-specific `extra`
fields, or OpenClaw `/v1/sandboxes` REST semantics are obsolete. The repo-truth
production config surface is `bernstein.yaml` + `.sdd/config.yaml` +
`BERNSTEIN_*` environment variables, and the OpenClaw runtime path is the
Gateway WebSocket bridge implemented in Bernstein.

---

## `local_endpoints` - Local-model worker tier

Named OpenAI-compatible endpoint profiles for local runtimes (ollama, LM
Studio, MLX servers). Role entries reference a profile by name and inherit
its `base_url`/`model`/`api_key_env`:

```yaml
local_endpoints:
  workhorse:
    base_url: http://127.0.0.1:11434/v1
    model: qwen2.5-coder:7b-instruct-q4_K_M
    engine: ollama          # free-form label recorded in the certification receipt
    timeout: 120            # request timeout in seconds
    # api_key_env: LOCAL_LLM_API_KEY  # NAME of an env var, never a literal key

role_model_policy:
  linter:      { endpoint: workhorse }
  test_writer: { endpoint: workhorse }
```

Low-stakes roles (`linter`, `test_writer`, `triage`, `doc_sweeper`) run on a
profile without further ceremony. Every other role is merge-critical and
requires a signed certification receipt produced by
`bernstein doctor --endpoint <url>`; an uncertified profile assigned to a
gated role fails config validation with the exact command to run. See
[Local endpoints](../reference/local-endpoints.md) for the conformance
subset, role tiers, and verified configurations.

## Provider availability (`provider_availability`)

Per-role provider fallback chains with conformance floors. Before dispatch
the scheduler health-probes the declared chain (probe results cached for
`probe_ttl_minutes`) and picks the first healthy element; the decision is
recorded as a routing receipt in the audit chain.

```yaml
provider_availability:
  probe_ttl_minutes: 5
  probes_enabled: true      # false for offline runs
  roles:
    developer:
      conformance_floor: advanced
      chain:
        - {adapter: claude, model: opus, conformance: expert}
        - {adapter: codex, model: gpt-5.2, conformance: advanced}
```

A chain element whose `conformance` is below the role's
`conformance_floor` fails config validation. Validate declared chains with
`bernstein doctor --failover-drill`. Full guide:
[Provider availability & failover](provider-availability.md).

## Fleet config plane (#2550)

Three named-configuration primitives share one discipline: every write,
rotation, and activation is an audit-chain event, every claim-time read is
pinned into task lineage, and history, divergence, and replay all resolve
from the chain rather than from live state. All three surfaces work offline;
none require a running server.

### Variables - `bernstein var`

A fleet variable is a named JSON value whose identity is its audit-chain
segment.

```bash
bernstein var set threshold 5        # records a fleet.var_set chain event
bernstein var set threshold 9        # old->new value hashes chained
bernstein var get threshold          # -> 9
bernstein var history threshold      # every write, offline from the chain
```

Each `set` records the old and new value hashes plus a per-name write
ordinal. A claim-time read (in the run path) pins `(name, value_hash,
chain_position)` into the reading task's lineage spine, and replay resolves
that pinned hash - never the live value - so a run replayed after N further
mutations reads byte-identically. When two workers read different values,
`var history` explains it from the chain alone: the write that landed
between their two pinned positions. Values live under
`.sdd/fleet/variables/` (content-addressed blobs plus a name index).

### Connection documents - `bernstein conn`

A connection document is a typed, named record (`prod-github`, `team-slack`)
that task specs reference by name. It carries no secret material - only a
broker secret *reference*, a scope, and connector defaults - and is signed
with the local Ed25519 install identity.

```bash
bernstein conn create prod-github --secret github_pat --scope repo:read
bernstein conn list
bernstein conn rotate prod-github --secret github_pat_v2   # zero spec edits
bernstein conn audit prod-github                           # every resolving task, offline
```

Rotation re-points every consumer at the next mint. Resolution runs only
through the secrets-broker mint path, so the raw secret is minted into a
short-lived token and registered for redaction; it never reaches an agent
environment or artifact. A document copied to another install refuses to
resolve (its signature does not verify against the copy's local identity),
and the refusal is itself an audit event. See
[secrets-broker.md](../security/secrets-broker.md#connection-documents-2550).

### Operating contexts - `bernstein ctx`

An operating context atomically pins server URL, store DSN, adapter
defaults, and a budget-envelope name as one named unit. (The `context`
command name is taken by the worker context-capsule surface (#2545), so this
fleet surface is `ctx`.)

```bash
bernstein ctx create staging --server-url https://staging --set budget=42
bernstein ctx use staging          # atomic activation, recorded on the chain
bernstein ctx show                 # the active context + its settings hash
bernstein ctx list
```

Activation inserts one `context` layer into the precedence chain, between
the project and global layers (see the precedence note below), and records a
`fleet.context_activate` event embedding the canonical effective-settings
hash. Two installs with identical context content produce a byte-identical
canonical document and an equal hash, so a run carries a configuration
identity a verifier recomputes; config drift becomes a detected hash
divergence with a named cause. With no context active, the existing
four-layer precedence and the `bernstein profile` perf command are
unchanged. Contexts live under `.sdd/fleet/contexts/`, with `active.json`
recording the activation.

Standalone CLI precedence with a context active is session > project >
**context** > global > default. A caller such as the dashboard runtime view can supply a seed override,
which takes precedence. See [global config](global-config.md#precedence).

### Verification

`bernstein audit verify` covers all three families through the HMAC chain
and an additional semantic pillar that checks variable write-ordinal
contiguity, value-hash lineage, and connection reference integrity. See
[audit-log.md](../security/audit-log.md#fleet-config-plane-events).
