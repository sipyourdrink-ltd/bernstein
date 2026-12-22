# Plans

**How do I write a plan YAML so Bernstein executes it?**

A plan is a declarative YAML file that describes a goal as a directed graph
of tasks. Stage ordering is explicit: a stage's tasks depend on tasks in the
stages named in its `depends_on` field; a stage gets no implicit prerequisite
from its position in the file. Steps inside a stage can run in parallel,
subject to available workers and other scheduling constraints. Bernstein loads
the plan, validates the graph, materialises each step as a `Task` row, and lets
the orchestrator schedule it. Anything you can do at the CLI by typing
`bernstein run --goal "..."` you can also describe declaratively as a plan
and re-run with `bernstein run --from-plan path/to/plan.yaml` - same
contract, reproducible inputs.

If you only have time for one sentence: **a plan is just YAML with
top-level `name`, `stages[].steps[]`, and optional knobs for budget /
agents / repos**. The rest of this page is the schema, validation flow,
generation, and a worked example.

---

## What a plan is

The runtime model is simple:

- A **plan** has one or more **stages**.
- A **stage** has one or more **steps**.
- A **step** becomes a **task** the orchestrator schedules onto an agent.
- **Stages** have no implicit ordering from their position in the plan. Every
  step in a stage depends on every step in the stages named in its
  `depends_on`; without that field, the stage gets no prerequisite from any
  earlier stage. Whether ready steps actually run in parallel still depends
  on available workers and other scheduling constraints.
- **Steps within a stage** can run in parallel - the loader marks each step in
  stage `B` as depending on every step title in stages `B.depends_on`, so
  no work in `B` starts until all of the named predecessor stages' steps are done.

This is the same data model the manager agent emits when planning from a
free-text goal, just expressed by hand.

### Plan steps, workflow nodes, and scenario task templates

A **plan step** is one entry in a stage's `steps` list; the plan loader
materialises it as a task row. A **workflow node** belongs to a workflow
graph and declares an agent action or shell command with dependencies on
other nodes; it is not another name for a plan step. A **scenario task
template** is a reusable task recipe in a scenario: invoking that scenario
instantiates its templates as tasks with the supplied context.

See [Workflow manifests](../operations/workflows.md) for the node graph and
[Routine / Scenario Bridge](../routine-scenarios.md) for scenario invocation.
These related concepts have separate schemas and entry points; the plan
schema below continues to describe stages and steps.

Source-of-truth files:
`src/bernstein/core/planning/plan_schema.py` (schema),
`src/bernstein/core/planning/plan_loader.py` (YAML → Task list),
`src/bernstein/core/planning/planner.py` (LLM-driven planning).

---

## YAML schema (top-level keys)

| Key | Type | Required | Meaning |
|-----|------|----------|---------|
| `name` | string | yes | Short plan name; appears in logs and is used as the orchestration goal. |
| `stages` | list | yes | Stages listed in plan order; cross-stage prerequisites are declared with `depends_on`. |
| `description` | string | no | Free-text summary of what the plan changes. |
| `cli` | string | no | Adapter for the run (`auto`, `claude`, `codex`, ...); the `--cli` flag wins. Per-step `cli` overrides this. |
| `budget` | string \| number | no | Spending cap (`"$10"`, `5.00`). `bernstein run --from-plan` applies it as the run cost cap; `--budget` / `--max-cost-usd` on the command line wins. |
| `max_agents` | integer | no | Parsed, but `bernstein run` does not apply it; `--from-plan` refuses a plan that sets it. Set `max_agents` in `bernstein.yaml`. |
| `constraints` | list[string] | no | Parsed, but `bernstein run` does not inject them; `--from-plan` refuses a plan that sets them. |
| `context_files` | list[string] | no | Reference files (worktree-relative) every worker on this plan should read. Stamped onto each task's `metadata["context_files"]` at load, listed in the worker's per-session CLAUDE.md at spawn, and content-addressed into the run record (see below). |
| `repos` | list[object] | no | Repo references for multi-repo plans. Each entry is `{path, branch?, name?}`; `path` is required. Parsed, but `bernstein run` does not apply them; `--from-plan` refuses a plan that sets them. |

Source: `plan_schema.py` (`PLAN_JSON_SCHEMA`).

### Stage fields

| Key | Type | Required | Meaning |
|-----|------|----------|---------|
| `name` | string | yes | Unique stage name (used in `depends_on`). |
| `steps` | list | yes | At least one step. |
| `description` | string | no | Human-readable summary. |
| `depends_on` | list[string] | no | Names of upstream stages that must complete first. |
| `repo` | string | no | Route every step in this stage to one repo (multi-repo plans only). |

Source: `plan_schema.py` (`_STAGE_SCHEMA`).

---

## Step (task) fields

Each step compiles into one `Task` (`bernstein.core.models.Task`) with the
fields below. Either `title` or `goal` is required (the latter is a legacy
alias).

| Key | Type | Default | Meaning |
|-----|------|---------|---------|
| `title` | string | - | Short title. **Required** unless `goal` is set. |
| `goal` | string | - | Legacy alias for `title`. |
| `description` | string | `title` | Detailed instructions injected into the agent prompt. |
| `role` | enum | `backend` | Specialist role; one of `adversary, analyst, architect, backend, ci-fixer, data, devops, docs, frontend, manager, ml-engineer, prompt-engineer, qa, resolver, retrieval, reviewer, security, visionary, vp` (`plan_schema.py`). |
| `priority` | int 1-5 | `2` | 1 = highest, 5 = lowest. Affects orchestrator ordering when multiple steps are ready. |
| `scope` | enum | `medium` | `small` (<30min), `medium` (30-90min), `large` (90min+). Influences cost/model picks. |
| `complexity` | enum | `medium` | `low`, `medium`, `high`. Drives router/cascade tier choice. |
| `dispatch_tier` | enum | `local` when omitted | Backend tier for the step: `local`, `edge`, `search`, `research`, or `sandbox`. Uses the runtime’s configured backend mapping. An explicit tier is preserved; for example, `dispatch_tier: local` keeps the step on `local`. Generated work without an explicit tier can be classified from task type and dispatch hints. Hand-written plans that omit this key default to `local`. An explicitly supplied `null` is not omission: validation and loading reject it; use one of the five supported tier names instead. |
| `model` | string | - | Override model with an adapter/provider-specific identifier, such as `provider/model-name`. |
| `effort` | enum | - | Effort knob: `low`, `normal`, `high`, `max`. |
| `estimated_minutes` | int | `30` | Used by the duration predictor and plan cost estimate. |
| `mode` | string | - | Execution mode (e.g. `batch`). |
| `cli` | string | - | Override adapter for this step only; recognized by both the loader and plan schema. |
| `repo` | string | - | Multi-repo: route this step to a named repo. Falls back to stage-level `repo`. |
| `depends_on_repo` | string | - | Cross-repo dependency: another repo must complete first. |
| `files` | list[string] | `[]` | File ownership for conflict detection - agents declare which files they will touch. Must be a list: a scalar value fails the load with `PlanLoadError` (#3534); an explicit `null` loads as `[]`. `plan validate` rejects non-string items; the load path currently coerces them to strings instead of rejecting (#3556). |
| `completion_signals` | list[object] | `[]` | Machine-checkable completion criteria (see below). |
| `artifact_spec` | object | - | Declared artifact contract (`kind`, `output_path`, `canonicalisation`, `criteria`); any kind but `code_diff` completes on a signed lineage receipt instead of a git commit. |
| `phases` | list[enum] | - | Opt-in split of the step into `research`, `plan`, `implement`, `verify` phases with distilled handoffs. |

Step-level `depends_on` is *not* on the schema - dependencies between
steps are declared at the **stage** level. The loader expands stage
dependencies into per-step `depends_on` lists when it builds the Task
objects (`plan_loader.py`).

Source: `plan_schema.py` (`_STEP_SCHEMA`).

### Completion signals

A step can declare zero or more signals the janitor uses to decide
whether the agent finished. Each signal is `{type, ...}` where the extra
keys depend on `type`:

| Type | Extra keys | Meaning |
|------|-----------|---------|
| `path_exists` | `path` | The given path must exist after the run. |
| `glob_exists` | `value` (glob) | Any path matching the glob must exist. |
| `test_passes` | `command` | Shell command must exit 0. |
| `file_contains` | `path`, `contains` | File must exist and include the substring. |
| `llm_review` | `value` (criteria) | LLM judge applies the given criteria. |
| `llm_judge` | `value` | Free-form LLM judgement. |
| `schema_valid` | `value` (JSON Schema) | Validate the produced artifact's canonical bytes. |
| `criteria_match` | `value` (predicate JSON) | Apply the closed artifact predicate set. |
| `hash_stable` | `value` (content hash) | Check the artifact's canonical content hash. |
| `figures_grounded` | `value` (`strict` or `warn`) | Check report figures against their lineage anchors. |
| `absence_verified` | `value` (tool_call_id) | The named tool call reported "nothing found" and its anchored coverage record proves what it searched. |

Artifact checks require a non-`code_diff` `artifact_spec` so the existing
artifact evaluator has the produced bytes in scope. Values and the existing
`path`/`command` aliases must be non-empty strings; malformed declared gates
fail validation and raise `PlanLoadError` during direct loading.

Source: `core/tasks/models.py` (`CompletionSignalType`), `plan_schema.py`,
`plan_loader.py`, `core/quality/janitor.py`.

---

## Plan validation: `bernstein plan validate`

`bernstein plan validate path/to/plan.yaml` runs four checks before the plan is
ever scheduled. `bernstein validate` remains registered as a deprecated alias
for the whole 3.x line and is unregistered in 4.0.0.

1. **Schema check** - required fields, enum values, integer ranges
   (`plan_schema.validate_plan()`, run by `plan_validate_cmd._check_schema`).
2. **Duplicate titles** - every step title must be unique within the plan
   (`plan_validate_cmd._check_duplicate_titles`).
3. **Dependency references** - every `depends_on` entry must point at a
   real upstream stage name (`_check_dependency_refs`).
4. **Cycle detection** - DFS over the stage DAG; reports any cycle
   (`_check_dependency_cycles`).

Plus warnings:

- **Unknown roles** - any role not in the registry-known list is flagged
  (`_check_unknown_roles`). Roles come from `templates/roles/`, which a project
  extends, so an unrecognised role is a warning and never an error.

**Exit code.** `0` when the plan is clean or carries warnings only, `1` when any
check reports an error - both spellings. A CI gate should branch on that rather
than grep the output. The schema check runs first and, when it finds anything,
the command reports those errors and stops without building the task graph.
Before any check, the command reads the file as UTF-8. A file with an invalid
UTF-8 byte, or one that raises an I/O error on read, exits `1` with
`Plan file could not be read: <path>: <reason>` and no traceback (#7870).

Common errors:

| Error | Fix |
|-------|-----|
| `Missing required top-level field 'stages'` | Add a `stages:` list at the root. |
| `stages[2]: missing required field 'name'` | Every stage must have a unique `name:`. |
| `stages[2].steps: must contain at least one step` | Empty stages aren't allowed. |
| `stages[2].steps[0]: step must have a 'title' or 'goal' field` | Add `title:` (preferred) or `goal:`. |
| `Task 'X' uses unknown role 'devsecops'` (warning, not an error) | Use one of the 19 known roles, or add the role under `templates/roles/`. |
| `Plan file must be a YAML mapping` | Top-level must be a dict, not a list. |
| `Cycle detected: a -> b -> a` | Break the dependency chain. |

Run validation in CI before merging plan files - schema drift and missing
deps are the two failure modes that bite hardest.

Source: `cli/commands/plan_validate_cmd.py`.

---

## Plan generation: `bernstein plan generate`

Hand-writing YAML is fine; for greenfield work let the LLM scaffold one:

```bash
bernstein plan generate "Add Redis-backed rate limiting to all API endpoints"

# Custom model / provider:
bernstein plan generate "Migrate auth from JWT to Paseto" \
  --model anthropic/claude-haiku-4-5 --provider openrouter

# Preview without writing:
bernstein plan generate "Add OpenTelemetry tracing" --dry-run

# Pin output path:
bernstein plan generate "Bump dependencies" -o plans/deps.yaml
```

What the command does (`cli/commands/plan_generate_cmd.py`):

1. **Gather repo context** - directory tree, `README.md`, top-level
   files, build config (capped at ~4 KB).
2. **Build prompt** - concatenates description + repo context + a system
   prompt asking for `name / description / stages / steps` YAML.
3. **Call LLM** - Haiku 4.5 by default (cheap; you usually iterate on the
   plan in your editor anyway). 2k token cap, temperature 0.3.
4. **Extract YAML** - strips markdown fences if the model wraps the answer.
5. **Inject defaults** - fills `name`/`description` from the user's input
   if the model omitted them.
6. **Estimate cost** - sums step complexities into a rough USD figure.
7. **Save** - to `plans/<slug>.yaml` (or `--output`); `--dry-run` prints
   to stdout.

The output is **never** auto-executed. You're expected to read it, edit
roles/scopes, and run `bernstein plan validate` before `bernstein run
--from-plan`.

There is also a higher-tier API in
`core/planning/plan_execute.py` (`build_plan`, `save_plan`), a library
API not currently called by the manager or the CLI - it picks the most
capable available planning model (Opus / o3) and produces
`GeneratedPlan` objects with per-task `recommended_model` selections
(`plan_execute.py`).

---

## Plan loading and execution

Use `bernstein run --seed policy.yaml --from-plan path.yaml` to run the
plan with a specific policy. An explicit `--seed` wins over
`BERNSTEIN_SEED_PATH`. Otherwise Bernstein looks in `.bernstein/` and then
the project root, checking `bernstein.yaml` before `bernstein.yml` in each.
An inline goal or plan can run without a seed if none is selected or found.

Only `--from-plan` may supply work for a seed that omits `goal`. If a
seed exists, an inline goal or positional `bernstein run path.yaml` still
requires a nonempty string `goal` in it. An invalid or unreadable selection
stops startup before cleanup or agent launch. Recovery reads and validates
the same path again.

The run retains the seed's policies, including evolution, gates, role
settings and concurrency. An inline goal or plan supplies the run goal.
Omitted options keep the configured values. Explicit `--model`, `--cli`
and `--cells` override them, including `--cells 1`. A plan's top-level
`cli` applies when the flag is absent. Step-specific routing and
dependencies stay attached to each task.

The loader rejects YAML without a staged plan and suggests `--seed` when
it recognizes a seed file. For a staged plan it follows these steps.

1. **Parse YAML** (`plan_loader.load_plan()`).
2. **Build a `PlanConfig`** - top-level metadata (name, description,
   constraints, repos, budget, max_agents, cli).
3. **Walk stages** - for each stage build an in-order list of step titles.
4. **Materialise tasks** - each step becomes a `Task` with:
   - `id = "plan-<stage_idx>-<step_idx>"` (replaced server-side once
     posted to `/tasks`).
   - `depends_on` populated from the upstream stages' step titles
     (cross-stage dependency expansion in `plan_loader.py`).
   - `owned_files` from the step's `files` list - used by the conflict
     detector so two parallel agents can't clobber each other.
   - `completion_signals` parsed and validated against the native task
     signal types; malformed declared gates raise `PlanLoadError` before dispatch.
5. **Resolve title→ID** - once all tasks have server-assigned IDs, the
   manager parser's `_resolve_depends_on` rewrites titles to UUIDs so the
   orchestrator can join.
6. **Post to `/tasks`** - each task is `POST`ed to the running Bernstein
   server (one HTTP call per step, with a 10 s timeout).

The planner and manager use the shared `core/tasks/task_body.py` builder
for this request. Declared completion signals and `metadata.context_files`
survive both paths; backlog tickets use the same signal serializer for
their `janitor_signals`. A field-classification test requires each new
`TaskCreate` field to be forwarded or explicitly excluded with a reason.
Administrative `run_id` membership remains an explicit REST caller choice;
these producers do not select a run or forward administrative membership
from arbitrary task metadata.

From here the run looks identical to a free-text goal: the orchestrator
ticks, the spawner picks up `OPEN` tasks whose `depends_on` are all
`DONE`, and the janitor verifies completion signals.

Repeat-runs: if you re-run the same plan, dedupe is **by title**, not by
plan-task-ID - the server's task store treats incoming tasks as new
unless your plan changes the title. For idempotent re-runs prefer
`bernstein replay` over re-posting.

---

## Workflow DSL (extended plans)

For DAGs with **conditional edges** and **retry loops**, Bernstein has a
sibling format in `core/planning/workflow_dsl.py`. It's a stricter
successor that adds:

- **Phases** - explicit gates (`plan`, `implement`, `verify`, `merge`)
  with `requires_approval` and `allowed_roles`.
- **Conditional edges** - `depends_on: [{source: x, condition: "status
  == 'failed'"}]` - the edge resolves only when the upstream task's
  output matches the predicate.
- **Retry loops** - `retry: {max_attempts: 3, until: "status == 'done'"}`.
- **Safe expression evaluator** - no `eval()`; AST is whitelisted to
  comparisons, boolean ops, attribute / subscript access, and literals
  (`workflow_dsl.py`).

Workflow DSL files live under `.bernstein/workflows/` and load by name
(`load_workflow_dsl(name)` in `workflow_dsl.py`).

Example (cribbed from the module docstring):

```yaml
name: ci-pipeline
version: "1.0.0"

phases:
  - name: plan
    allowed_roles: [manager, architect]
  - name: implement
    requires_approval: true
  - name: verify
    allowed_roles: [qa, security]
  - name: merge
    allowed_roles: [manager]

nodes:
  decompose:
    phase: plan
    role: manager

  build-api:
    phase: implement
    role: backend
    depends_on: [decompose]

  run-tests:
    phase: verify
    role: qa
    depends_on: [build-api]

  fix-bugs:
    phase: implement
    role: backend
    depends_on:
      - source: run-tests
        condition: "status == 'failed'"
    retry:
      max_attempts: 3
      until: "status == 'done'"

  deploy:
    phase: merge
    role: manager
    depends_on:
      - source: run-tests
        condition: "status == 'done'"
```

Use the plain plan format for linear work with explicit stage dependencies;
reach for the workflow DSL only when you need conditional edges or retry loops.

### Context files and the recorded attachment set

Plan-level `context_files` reach the workers, verifiably:

1. `load_plan()` stamps the declared list onto every produced task's
   `metadata["context_files"]`, and the task POST forwards that key, so
   the declaration survives to the stored task.
2. At spawn, the orchestrator lists the declared files in the worker's
   task-specific CLAUDE.md and resolves each path - in declared order -
   against the worker's worktree, content-addressing it as
   `(path, order, sha256)`.
3. The resolved set is recorded in the run journal as a
   `context.files_attached` event next to `agent_spawned`, so "which
   reference material did this worker see, at which content" is
   answerable offline. A verifier can recompute every digest from the
   files and match.
4. A declared path that does not resolve is recorded in its position
   with a reason code (`missing`, `is_directory`, `unreadable`,
   `outside_root`, `invalid`) and logged - never silently skipped. It
   does not abort the spawn.
5. An adapter whose `spawn()` accepts `context_files` or `owned_files`
   also receives them: the context files that resolved, and the owned
   files as declared. The `aider` adapter passes them as `--read` and
   `--file`; a context file inside the owned scope goes to `--file`. On
   resume, an absolute path inside the preserved worktree is passed as a
   relative one, because the worktree is renamed. Container, sandbox,
   runtime-bridge and in-process spawns do not forward these lists.

Backlog tickets declare the same field in Ticket Format v1 frontmatter;
see [operations/task_format.md](../operations/task_format.md). Source:
`src/bernstein/core/agents/context_attachments.py`.

---

## Working example: small backend feature

A minimal two-stage plan makes the predecessor explicit:

```yaml
name: two-step
stages:
  - name: prepare
    steps:
      - title: Prepare inputs
  - name: deliver
    depends_on: [prepare]
    steps:
      - title: Deliver result
```

Without `depends_on: [prepare]`, `deliver` would receive no prerequisite
from `prepare`, regardless of their order in this file.

A larger plan with three stages and explicit dependencies:

```yaml
name: rate-limit-api
description: Add Redis-backed rate limiting to the public API.

budget: "$5"

stages:
  - name: design
    description: Decide the algorithm and storage.
    steps:
      - title: "Pick rate-limit algorithm (token bucket vs sliding window)"
        role: architect
        complexity: medium
        scope: small

      - title: "Document Redis key schema"
        role: docs
        scope: small

  - name: implement
    description: Build the middleware + tests.
    depends_on: [design]
    steps:
      - title: "Add RateLimiter middleware"
        role: backend
        complexity: high
        scope: medium
        files:
          - src/api/middleware/rate_limiter.py
        completion_signals:
          - type: file_contains
            path: src/api/middleware/rate_limiter.py
            contains: "class RateLimiter"

      - title: "Wire middleware into FastAPI app"
        role: backend
        scope: small
        files:
          - src/api/app.py

      - title: "Write rate-limiter unit tests"
        role: qa
        scope: medium
        files:
          - tests/test_rate_limiter.py
        completion_signals:
          - type: test_passes
            command: pytest tests/test_rate_limiter.py -q

  - name: verify
    description: End-to-end check + docs update.
    depends_on: [implement]
    steps:
      - title: "Run full test suite"
        role: qa
        completion_signals:
          - type: test_passes
            command: pytest -q

      - title: "Update API reference"
        role: docs
        files:
          - docs/reference/openapi-reference.md
```

Validation:

```bash
bernstein plan validate plans/rate-limit-api.yaml
#   Stages: 3
#   Tasks: 7
#   Max parallel width: 3
# Plan is valid.
```

DAG:

```mermaid
graph TD
  D1["design: pick algorithm"]
  D2["design: document key schema"]
  I1["implement: middleware"]
  I2["implement: wire FastAPI"]
  I3["implement: tests"]
  V1["verify: full suite"]
  V2["verify: docs"]

  D1 --> I1
  D1 --> I2
  D1 --> I3
  D2 --> I1
  D2 --> I2
  D2 --> I3
  I1 --> V1
  I2 --> V1
  I3 --> V1
  I1 --> V2
  I2 --> V2
  I3 --> V2
```

Three stages, each fully blocking the next. The implement stage runs the
three steps in parallel, and verify only
fires once every implement task is `DONE`.

Run it:

```bash
bernstein run --from-plan plans/rate-limit-api.yaml
```

---

## Code pointers

| Concern | File |
|---------|------|
| JSON schema + manual validation | `src/bernstein/core/planning/plan_schema.py` |
| YAML loader (plan → tasks) | `src/bernstein/core/planning/plan_loader.py` |
| LLM-driven planning (manager agent) | `src/bernstein/core/planning/planner.py` |
| Plan-and-execute tier (cost-aware) | `src/bernstein/core/planning/plan_execute.py` |
| Markdown rendering for review | `src/bernstein/core/planning/plan_builder.py` |
| Workflow DSL (conditional DAG) | `src/bernstein/core/planning/workflow_dsl.py` |
| Role resolver | `src/bernstein/core/planning/role_resolver.py` |
| Duration predictor | `src/bernstein/core/planning/duration_predictor.py` |
| `bernstein plan validate` CLI | `src/bernstein/cli/commands/plan_validate_cmd.py` |
| `bernstein plan generate` CLI | `src/bernstein/cli/commands/plan_generate_cmd.py` |

See also: [`state-persistence.md`](state-persistence.md) for how plans
land in `.sdd/`, [`LIFECYCLE.md`](LIFECYCLE.md) for the per-task FSM the
orchestrator runs once a plan is loaded.

---

## Plan loader field behavior (v3.14.159+)

The plan loader validates fields strictly. This table documents the load-time behavior for each field type.

### Step fields

| Field | Accepted shapes | Rejected shapes | Default | Coercion |
|-------|-----------------|-----------------|---------|----------|
| `title` / `goal` | Non-empty string | Empty string, missing | — | — |
| `files` | `list[str]`, missing, `null` | Scalar, `list[non-str]` | `[]` (missing or `null`) | — |
| `attachments` | `list[str]`, missing, `null` | Scalar, `list[non-str]` | `[]` (missing or `null`) | — |
| `priority` | Integer | Float, string, boolean | — | — |
| `estimated_minutes` | Integer | Float, string, boolean | — | — |
| `role` | Known role enum | Unknown string | — | — |
| `scope` | Known scope enum | Unknown string | — | — |
| `complexity` | Known complexity enum | Unknown string | — | — |
| `model` | Non-empty string | Empty or non-string value | — | — |
| `effort` | Known effort enum | Unknown string | — | — |
| `completion_signals` | `list[CompletionSignal]` | — | `[]` (if missing) | — |

### Stage fields

| Field | Accepted shapes | Rejected shapes | Default | Coercion |
|-------|-----------------|-----------------|---------|----------|
| `name` | Non-empty string | Empty string, missing | — | — |
| `depends_on` | `list[str]`, missing, `null` | Scalar, `list[non-str]` | `[]` (missing or `null`) | — |

### Plan fields

| Field | Accepted shapes | Rejected shapes | Default | Coercion |
|-------|-----------------|-----------------|---------|----------|
| `name` | Non-empty string | Empty string, missing | — | — |
| `stages` | `list[Stage]` | Missing, non-list | — | — |
| `constraints` | `list[str]`, missing, `null` | Scalar, `list[non-str]` | `[]` (missing or `null`) | — |
| `context_files` | `list[str]`, missing, `null` | Scalar, `list[non-str]` | `[]` (missing or `null`) | — |

### Differences between load and validate

| Field | Load path | Validate path |
|-------|-----------|---------------|
| `files: null` | Treated as `[]` | Flagged as error |
| `files: [1, 2]` | Raises `PlanLoadError` | Flagged as error |
| `attachments: null` | Treated as `[]` | Not checked (loader-only) |
| `attachments: [1, 2]` | Raises `PlanLoadError` | Not checked (loader-only) |
| `constraints: null` | Treated as `[]` | Flagged as error |
| `constraints: "abc"` | Raises `PlanLoadError` | Flagged as error |
| `constraints: [1, 2]` | Raises `PlanLoadError` | Flagged as error |

Every list field is checked item by item at load, so a scalar string raises
rather than being iterated and a non-string item raises rather than being
coerced. The
loader's error names the level of the document the field was found at — `Plan`,
`Stage 'name'`, or `Step N in stage 'name'` — because the same field names
appear at more than one level and a reader given the wrong one goes looking for
a step that does not carry the field.

Strict loading of `attachments` is not the same as the field working. A plan
step's `attachments` is loaded and round-trips through `Task`, but no
production call site forwards it to `MultiModalContext` or an adapter, so it
never reaches the capability gate, audit event, lineage receipt, or worktree
pinning that CLI `--attach` goes through. That gap is tracked in #3555.

Explicit `null` is the one shape where load and validate still disagree by
design: the loader treats it as absent and returns `[]`, while `plan validate`
sees a present key whose value is not an array and flags it. Existing plans
rely on the loader's reading, so tightening it is a separate compatibility
decision, not part of the item-level strictness above.

### Compatibility window

Plan files written against the pre-3.14.159 lenient loader may fail on upgrade if they contain:
- Out-of-range enum values
- Scalar `files` or `attachments`
- Non-integer numeric fields

Run `bernstein plan validate <file>` to check before upgrading.

### The `dry-run --plan` exception

`bernstein dry-run --plan <file>` currently converts a load failure into an empty result and exits 0 (#3550). This is a known issue; use `bernstein plan validate <file>` for reliable error detection.
