# Cost Optimization Guide

Strategies for reducing API spend and compute costs when running Bernstein.

## Codex usage at completion

When a Codex CLI session ends, Bernstein can recover the input and output
token totals from the terminal JSON event (`turn.completed`) if the session
has no token sidecar yet. Cached input and reasoning output are already
included in those totals. This recovery runs at completion. Check your
provider's bill for actual charges, including cache discounts and rates
for your plan.

## Model selection

Model cost is typically the dominant expense. Bernstein selects models per-task based on complexity.

### Model tiers

| Tier | Use case | Relative cost |
|------|----------|---------------|
| Haiku / GPT-4o-mini | Simple refactors, formatting, test fixes | 1x |
| Sonnet / GPT-4o | Standard features, bug fixes, moderate complexity | 5-10x |
| Opus / o1 | Architecture decisions, complex multi-file changes | 20-50x |

### Configuring model routing

The orchestrator maps task complexity to models automatically. Default mapping (from `src/bernstein/core/defaults.py`, `PLAN.model_by_complexity`):

| Complexity | Default model |
|-----------|---------------|
| `low` | `haiku` |
| `medium` | `sonnet` |
| `high` | `opus` |

Override per-task in plan files:

```yaml
steps:
  - title: "Fix typo in README"
    complexity: low       # Routes to haiku
  - title: "Redesign auth system"
    complexity: high      # Routes to opus
```

### Cost impact of model choice

For a typical 100-task project:
- All opus: ~$50-150
- Mixed (default policy): ~$15-40
- All haiku: ~$3-8

The mixed approach usually delivers the best quality-to-cost ratio.

### MiniMax cost estimates

For new MiniMax text runs through `openai_agents`, select `MiniMax-M3.1-Flash`
with your configured MiniMax endpoint; `MiniMax-M3` remains available as an
explicit model choice. Existing saved model IDs are preserved. Direct
`https://api.minimax.io/v1` and `https://api.minimaxi.com/v1` runs retain the
model's `reasoning_content` across tool calls, alongside the assistant text,
tool arguments, and tool results.
Direct MiniMax runs require an `openai-agents` SDK that exposes the
reasoning-content replay-policy hook. When the installed SDK lacks that hook,
the runner reports `sdk_incompatible` and stops before dispatch rather than
silently dropping reasoning history.

Flash is estimated at $0.15 per million input tokens and $0.60 per million
output tokens, independently of the broader M3 model name. Its published
cache-read rate is $0.015 per million tokens; no cache-write price is assumed.
See [MiniMax's current pricing](https://platform.minimax.io/docs/guides/pricing-paygo).

The runner currently prices aggregate input/output tokens, so cached input is
still estimated at the ordinary input rate. Existing M3 estimates retain the
$0.60/$2.40 rates; they do not distinguish per-request context tiers or priority
service. Treat these values as budget estimates rather than invoice totals.

## Prompt caching

Prompt caching depends on the provider and adapter. Reuse stable role prompts
and project context where the provider supports it. For cache accounting, see
[Cost-aware scheduling](cost-aware-scheduling.md).

## Batch API usage

Enable the provider batch manager and optionally filter candidates by
case-insensitive substrings in task titles or descriptions:

```yaml
batch:
  enabled: true
  eligible: [documentation]
```

The dispatch path also checks task eligibility and adapter capabilities. See
[Batch routing](../architecture/batch-routing.md) for the route conditions.

## Run spending cap

Set `budget` to a scalar USD amount in `bernstein.yaml`:

```yaml
budget: "$50"
```

For pre-dispatch ceilings by model, pool, role, or run, see
[Cost-aware scheduling](cost-aware-scheduling.md).

### Hard cap via `--max-cost-usd`

For a hard ceiling that aborts the whole run rather than the
single offending task, use the per-run flag:

```bash
bernstein run plan.yaml --max-cost-usd 1.50
```

The flag writes its value to `BERNSTEIN_MAX_COST_USD` before
bootstrap. The orchestrator resolves the effective cap from
the following precedence chain:

1. `BERNSTEIN_MAX_COST_USD` env var (set by the CLI flag).
2. `.sdd/runtime/run_config.json` (`budget_usd`).
3. `budget` in `bernstein.yaml` (parsed into `SeedConfig.budget_usd`).
4. Default `0.0` (= unlimited).

Three thresholds fire as cumulative spend rises: warn at 80%,
critical at 95%, hard stop at 100%. On hard stop the orchestrator
drains live agents, persists state, and exits. Non-positive values
normalise to `0.0` (unlimited); invalid env values are logged at
warning level so a typo never silently disables the guard.

### How token estimates affect the cap

The pre-spawn estimate, live tracker and runner's `.tokens` recovery path
use the longest matching key in the built-in price table, ignoring case.
For example, `openai/gpt-5.4-mini` matches `gpt-5.4-mini`. A matching name
alone cannot confirm the provider, version, service tier or invoice price.

Before dispatch, `estimate_spawn_cost` prices predicted input and output
counts without a cache breakdown. An unmatched model contributes zero
dollars to that estimate. Its usage can still count against the live cap.

A sidecar supplies total input and output counts. The tracker can also
accept separate cache counts when the caller excludes them from ordinary
input. It uses the input rate for a missing or null cache rate and honors
an explicit zero. A sidecar without a cache breakdown cannot apply cache
discounts.

If no price matches, the runner keeps the tokens, records `priced=False`
and zero dollars, and warns once per model name per process. For budget
checks without an explicit dollar amount, the tracker uses its blended
rate table, then USD 0.005 per 1,000 tokens if no blended rate matches.
An unknown model with 1,100 tokens can therefore count as USD 0.0055
against the run cap. A lower later report never refunds recorded spend.

### Model fallback after provider errors

Configure an ordered `model_fallback.fallback_chain` for supported provider
failures. The default strike limit is 3. Connection timeouts and HTTP status
codes `429`, `503`, and `529` count by default. A run budget halt follows the
spending-cap rules above. See [Configuration Reference](CONFIG.md#model-fallback).

## Context window optimization

### Scope and file isolation

Use `scope` (`small`, `medium`, `large`) and `files` to limit context per task:

```yaml
steps:
  - title: "Add validation to User model"
    scope: small
    files:
      - "src/models/user.py"
      - "tests/test_user.py"
```

Narrow scopes and explicit file lists mean:
- Fewer files loaded into context
- Fewer tokens consumed
- Lower cost per task
- Better conflict detection (via `files` field)

### Context files

Use `context_files` in `bernstein.yaml` to list the files to include in agent
context. Keep that list focused on files the agents need for the run.

## Spend visibility

Bernstein tracks token usage and provides cost breakdowns via `bernstein cost`:

```bash
# View current run cost
bernstein cost

# View cost breakdown by model
bernstein cost --by model

# View cost breakdown by agent
bernstein cost --by agent

# View cost for last 24 hours
bernstein cost --last 24h

# JSON output for scripting
bernstein cost --json
```

Cost forecasting is handled by `src/bernstein/core/cost/spend_forecast.py` and `src/bernstein/core/cost/cost_forecast.py`.

### Run savings summary

Every `bernstein run` ends with a summary card. Since `v1.10.1` the card
includes a **Model routing savings** row that estimates how much spend
the cascade router avoided versus running the same plan single-shot
through the most expensive routed model.

```text
╭─────────────────────── Run Complete ───────────────────────╮
│ Metric                                          Value      │
│ Tasks completed                                 12/12      │
│ Total time                                      4m 18s     │
│ Total cost                                      $0.4231    │
│ Cost per task                                   $0.0353    │
│ Model routing savings                           $1.8742    │
│ Quality score                                   92%        │
╰────────────────────────────────────────────────────────────╯
```

The same number is persisted to `.sdd/runs/<run-id>/summary.json`
(`routing_savings_usd`) for `bernstein recap` and downstream dashboards.

**Baseline anchor.** The comparison model is **Opus** - the most
expensive tier in the default cascade (`sonnet → opus`). Picking
the top of the cascade gives an intentionally generous "what if I had
just used the smartest model for everything" number; the buyer-facing
question the card is built to answer.

**How it is computed.** For every completed task the run priced through
something other than Opus, multiply its total tokens (prompt +
completion) by the Opus per-1K rate, subtract the actual spend, and sum
the positive deltas. Tasks already routed to Opus, fast-path bypasses,
and zero-token tasks contribute nothing. Implementation:
`compute_savings_vs_opus()` in `src/bernstein/core/cost/cost.py`,
wrapped by `calculate_savings()` in
`src/bernstein/core/cost/savings_calculator.py`.

**Caveats.**

- This is an **estimate**, not a counterfactual replay. Opus would have
  used a different prompt strategy and likely a different token count;
  the number assumes identical token usage across tiers.
- Savings can read as zero on a run that was already 100% Opus or 100%
  fast-path - there is nothing to compare.
- Token rates come from the static catalogue in
  `_MODEL_COST_USD_PER_1K`. When provider pricing changes, the catalogue
  needs to move with it, otherwise the savings number drifts.

For a multi-run aggregate of the same comparison see `bernstein cost` -
the `--json` payload includes `savings_vs_opus_usd` over the configured
window.

## Cost monitoring

The run emits warnings at the spending thresholds described above. Use the
cost commands in this guide to inspect spend, and see
[OTLP export](../observability/otlp-export.md) for telemetry configuration.

To inspect an existing call, copy its `id` from the first command into the second.

```bash
bernstein cost model-call list --sdd-dir .sdd --limit 1
bernstein cost model-call show --sdd-dir .sdd --record-id 'ID_FROM_LIST'
```

The ledger syncs a `running` row before a recorded adapter call or replay
starts, and before a spawn publishes its model-call ID. An admission write
error stops that launch. On POSIX the ledger creates its prompt/output file
with owner-only permissions and restricts older files on their next append.
If a terminal write fails during session cleanup, the log names the call ID
and cleanup continues. After restoring storage, check the recorded status and
retry a known outcome with `ModelCallLedger.finalize_call(id, ...)`.

Exact adapter replay uses the recorded direct operation and its canonical
registry key, resolved model version, validated parameters and schema version.
The CLI version flags assert what the adapter reports. A mismatched assertion
stops the call before admission. Registered aliases for the same implementation
share an identity. A caching wrapper uses its inner adapter’s schema and
capabilities. A library-supplied unregistered adapter can reuse or replay in
the same ledger instance. Register it under a stable key for replay after
reopening the ledger. Older records without an operation kind remain inspectable. A
spawn, an untyped historical record, or a callback cannot be executed through
the direct adapter replay command. Long-lived readers pick up committed external
appends on their next lookup. Replacing or truncating the ledger rebuilds the
local record index.

An OpenClaw call records the model override and thinking level sent to the
gateway. An omitted model stays empty. The accepted session, trace and cost
observation use those settings. A local fallback keeps its original route.
The accepted endpoint receipt names the bridge and the submitted model. Its
provider-endpoint and model-vendor fields stay empty when the gateway supplies
no such information. Ordinary spawns leave `journal_entry_id` empty. A caller
holding a work-ledger entry can supply its entry hash explicitly.

For local direct spawns and resumes, the ledger records the validated effort,
timeout, task scope, supported retry multiplier and any explicit turn cap the
executing adapter accepts. Numeric sampling fields are recorded when the
adapter receives them. The in-process path carries effort, timeout and supported
sampling. A validator that adds an unrepresentable option or drops a requested
field stops the attempt before a running row or worker is created. MCP servers,
endpoint strings and other configuration stay outside the model-parameter map.
Sandbox and container command builders retain their fixed transport settings.

On a natural in-process exit, a zero exit code produces `status: succeeded`.
A nonzero exit produces `status: failed` and an exit diagnostic in `error`.
When the adapter supplies a readable output log, `output_text` retains its
last 4,096 characters. A failed call with no available output has an empty
`output_text`. An older record reporting an unknown exit cannot establish
the worker's actual exit code.

After a worker has been reaped, completion accounting uses the trace for the
assigned agent and task to recover the model and model-call ID. A live usage
sample and a later completion report then count the same cumulative tokens
once, including when a batch shares one worker's token log. An older trace can
still identify the model. A retained usage row can supply a missing call ID
when it identifies a single matching attempt.

## Cost comparison: Bernstein vs. manual

For a typical 50-task feature:

| Approach | Time | API cost | Total cost (incl. engineer time) |
|----------|------|----------|----------------------------------|
| Manual (engineer + Copilot) | 40 hours | ~$5 | ~$4000+ |
| Bernstein (mixed models) | 2-4 hours | ~$20-40 | ~$200-400 |
| Bernstein (all opus) | 2-4 hours | ~$60-100 | ~$260-500 |

The cost savings come from parallelization and reduced engineer time, not cheaper API calls. Optimize for elapsed time first, API cost second.
