# Quality Pipeline

Audience: developers who want to understand how Bernstein decides whether
agent output is good enough to merge.

## Overview

After every agent finishes a task, Bernstein runs the **janitor**, which
combines two complementary verification surfaces. The first is a
**structured-signal verifier** that evaluates declarative completion signals
attached to the task (file exists, test passes, regex match). The second is
the **gate pipeline** - a configurable sequence of build/lint/type/test/security
gates that runs on the actual diff. Only when both layers agree does the task
move toward merge.

If verification fails, Bernstein doesn't just block - it feeds the failure
back into the cascade-router via `record_and_escalate()`, which retries the
task on a more capable model in the same chain. An optional **cross-model
verifier** runs the diff past a *second* model from a different provider for
A/B-style review; this layer is shipped but disabled by default. The result
is a deterministic, programmable quality gate where escalation cost is
bounded by the cascade order and observable through `.sdd/metrics/`.

## The Janitor

Source: `src/bernstein/core/quality/janitor.py`. The janitor is the
post-completion verification entry point. Inputs: a `Task` and the
worktree path. Outputs: a `JanitorResult` per signal evaluated.

The janitor evaluates each `CompletionSignal` declared on the task
(`evaluate_signal()` in `janitor.py`):

| Signal type      | Behaviour                                                               |
| ---------------- | ----------------------------------------------------------------------- |
| `path_exists`    | File or directory exists at the given relative path.                    |
| `glob_exists`    | At least one file matches the glob.                                     |
| `test_passes`    | The operator-approved check ID resolves to an isolated argv invocation that exits 0.            |
| `file_contains`  | The file exists and contains the given substring (value `path :: needle`). |
| `llm_review`     | Synchronous LLM review against a written rubric.                        |
| `llm_judge`      | Async LLM judge (`judge_task()` in `janitor.py`); used for ambiguous tasks. |
| `absence_verified` | The claim is an *absence* ("no occurrences found"). `value` is the `tool_call_id` that reported it; the signal passes only when that call's recorded coverage payload hash-matches a `coverage` lineage entry anchored to the same `tool_call_id` and describes a complete, exit-checked walk. Every missing or mismatched piece fails closed as `unverified`. |
| `schema_valid` / `criteria_match` / `hash_stable` / `figures_grounded` | Artifact-mode criteria over the produced artifact's canonical bytes. They fail closed on the filesystem path; only `evaluate_artifact_signals()`, called with the artifact in scope, can pass one. |

A `test_passes` command is resolved against the tree before it runs. The path in
the signal is written when the task is planned, not read off the suite, so the
two drift: a plan mirroring `src/bernstein/core/security/` asks for
`tests/unit/core/security/test_policy.py` while the file lives at
`tests/unit/test_policy.py`. pytest then exits during collection without running
anything, and the task is rejected over a path the agent never chose.
`_resolve_test_path_command()` rewrites the command onto the file that exists,
but only when exactly one file under the declared root carries that basename. A
basename absent everywhere means the test was never written, and an ambiguous
one means the janitor cannot tell which was meant; both keep the original path
so the command fails honestly.

Which evaluator runs is decided by the task's declared artifact kind.
`verify_task_completion()` (`core/tasks/artifact_completion.py`) is the seam the
completion paths call: a `code_diff` task falls through to `verify_task()`
below, unchanged; an artifact-mode task is evaluated against the artifact it
produced and completes on a signed lineage receipt rather than a commit. See
[../operations/artifacts.md](../operations/artifacts.md).

`verify_task()` (`janitor.py`) reduces all signals to a single
pass/fail and a list of failure descriptions. The async
`run_janitor()` entry point (`janitor.py`) is what the
orchestrator calls after each agent completes. It mixes synchronous
signal evaluation with async LLM judges (`judge_task()`), enforces a per-judge `CompletionBudget`, and emits one
`JanitorResult` per evaluated task.

A task without completion signals gives `verify_task()` nothing to check, so it
passes on its agent's word. The orchestrator then asks git
(`core/tasks/unchanged_work.py`): when the task had to change files and its
agent left the worktree as it was, the task is retried with that reason instead
of being recorded as done. The same check runs when an agent exits 0 without
reporting completion. When git cannot tell, for example because the agent ran in
the main checkout, the agent's word stands. The tasks that may end without a
change are listed in
[Troubleshooting](../operations/TROUBLESHOOTING.md#24-task-fails-with-finished-without-changing-anything).

Two LLM-mediated paths exist for ambiguous verification:

- **`llm_review`** - synchronous, runs once per signal, expects a
  `PASS` / `FAIL` first line against a rubric (`janitor.py:_check_llm_review`).
- **`llm_judge`** - async with retry. `JUDGE_MODEL = "anthropic/
  claude-sonnet-4.5"`, `JUDGE_MAX_TOKENS = 1024`,
  `JUDGE_CONFIDENCE_THRESHOLD = 0.7`; below the threshold, results are
  flagged for human review (`janitor.py`). The judge prompt template
  lives in `prompts/judge.md`.

The janitor never blocks merge by itself - it produces results that the
orchestrator interprets. A failed janitor verification is the first
escalation trigger consulted by the cascade-router (see
[Pipeline → cascade-router escalation](#pipeline-cascade-router-escalation)
below).

## Gates

Source: `src/bernstein/core/quality/gate_pipeline.py`,
`src/bernstein/core/quality/quality_gates.py`,
`src/bernstein/core/quality/gate_runner.py`,
`src/bernstein/core/quality/gate_plugins.py`.

A **gate** is a discrete check with a unique name, a required/optional
flag, and an execution condition. Gates run on the diff after every agent
completion, in the order the configured pipeline lists them.

The full set of recognised built-in gate names lives in
`gate_pipeline.py:VALID_GATE_NAMES`. The default pipeline,
synthesised when `quality_gates.pipeline` is not explicitly set, is
`build_default_pipeline()` in `gate_pipeline.py`, driven by the
`_DEFAULT_GATE_SPECS` table in the same file. Each entry is
`(config_flag, gate_name, required, condition)`.

Default required gates (only those whose `quality_gates.<flag>: true`):

| Gate name                | Default flag                | Default condition  | Default `required`? |
| ------------------------ | --------------------------- | ------------------ | ------------------- |
| `lint`                   | `lint: true`                | `always`           | required            |
| `type_check`             | `type_check: false`         | `python_changed`   | required (if on)    |
| `tests`                  | `tests: false`              | `python_changed`   | required (if on)    |
| `security_scan`          | `security_scan: false`      | `python_changed`   | required            |
| `complexity_check`       | `complexity_check: false`   | `python_changed`   | required            |
| `pii_scan`               | `pii_scan: true`            | `any_changed`      | required            |
| `dlp_scan`               | `dlp_scan: true`            | `any_changed`      | required            |
| `merge_conflict`         | `merge_conflict_check`      | `any_changed`      | required            |
| `run_config`             | `run_config: true`          | `always`           | required            |
| `coverage_delta`         | `coverage_delta`            | `python_changed`   | required            |
| `dep_audit`              | `dep_audit`                 | `deps_changed`     | required            |
| `import_cycle`           | `import_cycle_check`        | `python_changed`   | required            |
| `intent_verification`    | `intent_verification`       | `any_changed`      | required            |
| `mutation_testing`       | `mutation_testing`          | `python_changed`   | required            |
| `dead_code`              | `dead_code_check: false`    | `python_changed`   | optional            |
| `comment_quality`        | `comment_quality_check`     | `python_changed`   | optional            |
| `auto_format`            | `auto_format`               | `any_changed`      | optional            |
| `large_file`             | `large_file_check`          | `any_changed`      | optional            |
| `integration_test_gen`   | `integration_test_gen`      | `python_changed`   | required            |
| `review_rubric`          | `review_rubric`             | `python_changed`   | required            |
| `test_expansion`         | `test_expansion`            | `python_changed`   | optional            |
| `agent_test_mutation`    | `agent_test_mutation`       | `tests_changed`    | required            |
| `behavior_probe`         | `behavior_probe`            | `python_changed`   | optional            |
| `migration_reversibility` | `migration_reversibility_check` | `any_changed`  | required            |
| `benchmark`              | `benchmark.enabled`         | `always`           | required            |
| `incident_evals`         | (no flag; not available)    | `always`           | required            |

`incident_evals` is not available: `_DEFAULT_GATE_SPECS` lists it, but
`QualityGatesConfig` has no `incident_evals` flag, so the default pipeline
never includes it, and `GateRunner` has no handler for it, so naming it in
an explicit `quality_gates.pipeline` fails with
`ValueError: Unsupported gate name: 'incident_evals'`.

A failing **required** gate hard-blocks merge. A failing **optional** gate
is reported but does not block.

`intent_verification` asks a model whether the change does what the task
asked. When the model cannot be reached or its reply cannot be read, the gate
is `inconclusive`, not passed. A required gate then blocks, as a failure
would, unless both `block_on_no` and `block_on_partial` are off. An
`inconclusive` result is not reused, so the next run asks again, and no
gate-repair task is created when nothing else blocks.

The optional `test_expansion` gate checks whether each changed Python source
module has a static import path from a test file changed in the same task.
It does not prove that the test calls or executes any changed symbol, and
cannot observe dynamic imports. A placeholder that imports an unrelated symbol
from a module reaching the changed module can still pass; the gate-evasion
fixture measures the narrower no-module-import case.

A bounded process-local import index is keyed by the complete source/test scope
and file contents, including unchanged intermediate imports and newly added or
deleted modules. Warm calls reuse the parsed graph, not the gate result. A fresh
process still pays the cold build cost; there is no persisted index format or
write to the test selector's CLI cache. Flat-layout scans prune hidden,
virtualenv, dependency and build directories before parsing. A local macOS /
Python 3.14 check of the real repository measured 26.30 s cold and 0.75 s
warm across two runner instances, with one graph build. These timings are
observations, not a timeout guarantee; the cold build has no hard deadline.

`behavior_probe` is the only gate that executes the changed code against
inputs the worker did not choose (`behavior_probe.py`). It walks the diff with
`ast`, turns each parameter annotation into a fixed list of boundary values
(empty/singleton/large collection, zero/negative/large int, empty/blank/long
string, `None` where the annotation admits it) and runs one probe per
subprocess in the worktree.

Its claim is **crash-level, not semantic**. A probe is red only when the
callable raises an exception its own docstring does not document, returns a
value whose type contradicts its return annotation, or does not return inside
the per-callable budget. The gate never asserts what a callable *should* have
computed - that judgement stays with the review lane.

Derivation uses no model and no randomness: the boundary vocabulary and the
ordering of argument combinations are fixed, so the same files at the same
content yield a byte-identical probe set. Its SHA-256 (`probe_set_hash`), the
per-probe outcomes and the minimal failing input are attached to the gate
result as `metadata["probe_receipt"]`, so a red verdict names the exact call
that produced it. Callables the deriver could not turn into inputs are listed
in the receipt with a reason code (`missing-annotation`,
`unsupported-annotation`, `receiver-required`, `async-callable`,
`variadic-parameter`, `keyword-only-parameter`, `unparsable-module`,
`cap-exceeded`) - absence is recorded, never silent. Runtime is bounded by
`behavior_probe_per_callable_timeout_s`, `behavior_probe_gate_timeout_s` and
the two probe caps.

`agent_test_mutation` checks new and changed mock calls before running
mutmut (#6150). A bare mock accepts attributes that the real object lacks.
Give `Mock`, `MagicMock`, `AsyncMock`, `NonCallableMock` and
`NonCallableMagicMock` a positional spec, `spec=` or `spec_set=`. You can
also use `create_autospec(...)`. For `patch("first_party.symbol")`, use
`autospec=True`, `spec=`, `spec_set=`, a replacement in `new=` or the
second positional argument, or `new_callable=`. Values such as `spec=None`,
`autospec=False` and `new=DEFAULT` leave the mock unrestricted.

The gate compares call expressions with Git, so an unrelated assertion edit
leaves a legacy mock alone. Removing the only spec from a multiline call
counts as a change. Each violation produces a
`path:line: mock without a spec: ...` finding and stops the mutation run.
If Git evidence or test source is unavailable, the verdict is
`inconclusive`. A required step blocks until the evidence is available.
See the [comparison rules and exclusions](../sdd/agent-test-mutation.md).

Gate conditions (`VALID_GATE_CONDITIONS` in `gate_pipeline.py`) gate execution by what changed:
`always`, `python_changed`, `tests_changed`, `any_changed`, `deps_changed`.
The legacy condition string `changed_files.any('.py')` is normalised to
`python_changed` (`normalize_gate_condition()`).

### Environment of gate commands

Gate commands run code the agent wrote, such as its tests and build scripts.
They get a filtered environment, not a copy of the orchestrator's
(`core/quality/gate_env.py`):

| Group | Reaches the command? |
| ----- | -------------------- |
| The [agent base allowlist](../operations/env-isolation.md), except `SSH_AUTH_SOCK`, `BERNSTEIN_HOOK_SECRET` and `CF_ACCESS_*` | yes |
| Cache and toolchain locations of uv, pip, pyenv, npm, pnpm, yarn, Cargo, Go and Java | yes |
| Proxy variables, including a password inside a proxy URL | yes |
| Certificate variables, `LD_LIBRARY_PATH`, Windows system variables, `CI`, `GITHUB_ACTIONS`, `NO_COLOR`, `FORCE_COLOR`, `TZ` | yes |
| Switches that restrict a tool: offline and lock switches of uv, `UV_PYTHON_DOWNLOADS`, `PIP_NO_INDEX`, `npm_config_offline`, `CARGO_NET_OFFLINE`, `GOTOOLCHAIN`, `GIT_TERMINAL_PROMPT`, `GIT_ALLOW_PROTOCOL`; Bernstein's network posture | yes |
| Names listed in `quality_gates.env_passthrough` | yes |
| `BERNSTEIN_AUTH_TOKEN`, `BERNSTEIN_AGENT_TOKEN`, `BERNSTEIN_HOOK_SECRET`, `CF_ACCESS_*` | never, even when listed |
| Package index, registry and mirror settings, for example `PIP_INDEX_URL`, `UV_INDEX_URL`, `UV_DEFAULT_INDEX`, `npm_config_registry`, `NPM_CONFIG_USERCONFIG`, `GOPROXY` | no, with a warning |
| Everything else, for example `DATABASE_URL`, provider keys and private index credentials | no |

A suite that needs one of the withheld variables names it:

```yaml
quality_gates:
  tests: true
  env_passthrough: [DATABASE_URL, UV_INDEX_PRIVATE_PASSWORD]
```

List names only: a value or a wildcard is rejected when the seed is parsed.
Agent-written code can read every variable you list, so prefer credentials made
for testing.

**Private index or mirror.** A token can sit in any part of an index URL, so
these variables are withheld. Without them a tool uses its configuration files
or the public registry. There an install can fail, or fetch a public package
with the same name as a private one. If you set your index in the environment,
list the variable:

```yaml
quality_gates:
  env_passthrough: [UV_DEFAULT_INDEX]
```

Each gate run that starts a command logs once what it withheld, names only:
index and mirror settings as a `WARNING`, the rest at `INFO`. The details of a
failed gate end with a line that names up to six withheld variables, first those
its output mentions. An agent that repairs the failure sees that line too.

Changing `env_passthrough`, or setting or unsetting a listed variable, changes
the gate cache key, so the gate runs again. Changing only the value of a listed
variable does not: remove `.sdd/caching/gate_cache.json` to run the gate again.

**This is not a sandbox.** A gate command still runs as the same user on the
same host. It can read the files that user can read, including credential files,
and it can use the network. Gate plugins run inside the Bernstein process and
are not filtered at all. Commands from `.bernstein/rules.yaml` are not filtered
yet either.

### Adding a custom gate

Custom gates plug in through the `bernstein.gates` entry-point group
(`GatePluginRegistry` in `gate_plugins.py`) or via a Python file dropped into
`.bernstein/gates/*.py` (`GatePluginRegistry`). Both modes load
classes that subclass `GatePlugin` (`gate_plugins.py`):

```python
from pathlib import Path
from bernstein.core.quality.gate_plugins import GatePlugin
from bernstein.core.quality.gate_runner import GateResult


class NoFooGate(GatePlugin):
    @property
    def name(self) -> str:
        return "no_foo"

    @property
    def required(self) -> bool:
        return True

    @property
    def condition(self) -> str:
        return "any_changed"

    def run(
        self,
        changed_files: list[str],
        run_dir: Path,
        task_title: str,
        task_description: str,
    ) -> GateResult:
        offending = [f for f in changed_files if "foo" in Path(f).read_text()]
        passed = not offending
        return GateResult(
            name=self.name,
            status="pass" if passed else "fail",
            required=self.required,
            blocked=not passed,
            cached=False,
            duration_ms=0,
            details=f"Found 'foo' in {offending}" if offending else "Clean",
        )
```

Register via `pyproject.toml`:

```toml
[project.entry-points."bernstein.gates"]
no_foo = "my_pkg.gates:NoFooGate"
```

The plugin name must not collide with a built-in
(`GatePluginRegistry`). Names are validated and duplicates raise.
File-based plugins under `.bernstein/gates/` are loaded for ad-hoc
project-local checks; they have the same lifecycle but are not packaged.

## Cross-model verifier

Source: `src/bernstein/core/quality/cross_model_verifier.py`. This is the
"writer != reviewer" layer: after an agent finishes, the diff is sent to
a *different* model (a cheap one from a different provider) with a
focused code-review prompt.

The default reviewer mapping (`_WRITER_TO_REVIEWER` in `cross_model_verifier.py`):

| Writer family contains | Reviewer model                        |
| ---------------------- | ------------------------------------- |
| `claude`               | `google/gemini-3.5-flash-lite`        |
| `gemini`               | `anthropic/claude-haiku-4.5`          |
| `gpt`                  | `google/gemini-3.5-flash-lite`        |
| `codex` / `qwen`       | `anthropic/claude-haiku-4.5`          |

`CrossModelVerifierConfig` is `enabled=True` *as a class
default*, but the orchestrator treats it as off unless
`OrchestratorConfig.cross_model_verify` carries a
`CrossModelVerifierConfig` (no `bernstein.yaml` key populates it today).

The reviewer is asked for one of two verdicts (`_REVIEW_PROMPT_TEMPLATE`):

- `approve` - diff is fine.
- `request_changes` - diff has issues. When `block_on_issues=True`
  (default), this prevents merge and creates a fix task; otherwise
  findings are logged only.

When the call fails, or the reply holds neither verdict, the result is
`inconclusive`: no review took place. With `block_on_issues=True` this
prevents merge, but creates no fix task, because there is no issue to fix.
With `block_on_issues=False` the task continues and the log says that no
review took place. A reply without a verdict is not cached, so the next
attempt asks the reviewer again.

A task that is held by either check goes through the usual handling of a
failed verification, which repeats the agent's work and not only the review.
With the default limits an outage that lasts can cost up to five full agent
runs: the first one, two reopens, and two retries after the task has failed.
The finished work is kept, on a `salvage/<session>` branch (uncommitted edits)
or under `refs/graveyard/` (unmerged commits), but the next run does not
continue from it.

For higher-stakes deployments, `voting_config: VotingConfig` lets you
elect multiple reviewer models and apply quorum logic
(`CrossModelVerifierConfig.voting_config`). A single reviewer is the default
QUORUM(1,1) behaviour.

Cost controls baked into the module (`_MAX_DIFF_CHARS`, `_MAX_TOKENS`, `_PROVIDER`): diff truncated at 12,000
chars, response capped at 512 tokens, `provider="openrouter"`. With
default reviewers this is in the cents-per-task range.

## Pipeline → cascade-router escalation

The whole pipeline exists to feed information back into the cascade-
router so weaker-but-cheaper models can be tried first. The escalation
contract is in `src/bernstein/core/routing/cascade_router.py`.

After the orchestrator records a completed attempt, it calls
`CascadeRouter.record_and_escalate(chain_id, task, attempt,
janitor_passed=..., output=...)` (`cascade_router.py`). The
function consults `_should_escalate()` in this order:

1. **Hard task failure** - `attempt.success=False` with no other context →
   escalate.
2. **Janitor verification failure** - `janitor_passed=False` → escalate. This is the wire from janitor results into model
   escalation.
3. **Low-confidence regex on agent output** - `detect_low_confidence()`
   scans the last 2,000 chars for phrases like `"I'm not sure"`,
   `"partial implementation"`, `"TODO: escalat"` (`_LOW_CONFIDENCE_PATTERN`). When matched, escalate.
4. **Explicit failure flag** - `attempt.success=False` after the above
   checks.

If any trigger fires, the cascade list (`_cascade_for_task()`) is
consulted: tasks step `sonnet → opus`. The earlier `haiku` tier was
retired, so standard and high-stakes tasks now share the same chain.
When the current model is already at the top, escalation gives up.

The bandit (`EpsilonGreedyBandit` from `core/cost/cost.py`) is updated on
every observation (`cascade_router.py`). On the next call to
`select()` for a fresh task, the router proactively skips a tier when
`observations >= MIN_OBSERVATIONS` and `success_rate < QUALITY_THRESHOLD`
- i.e. the bandit learns "sonnet rarely works for role=qa, start at
opus."

Chain reports persist to `.sdd/metrics/cascade_chains.jsonl`
(`save_chain()`). Each line lists every attempt with
`{model, cost_usd, latency_s, success, escalated, escalation_reason}`,
the final model, total cost, and `saved_vs_direct_opus_usd`.

The full cross-adapter (rather than intra-Claude) story - what happens on
rate-limit / timeout / API error - lives in
`core/routing/cascade.py:CascadeFallbackManager`. Both surfaces are
documented end-to-end in [Model routing](model-routing.md).

## Configuration

All knobs live under `quality_gates.*` in `bernstein.yaml`. The dataclass
that defines them is `QualityGatesConfig`
(`core/quality/quality_gates.py`). Highlights:

```yaml
quality_gates:
  enabled: true                  # master switch
  lint: true
  lint_command: "ruff check ."
  type_check: false
  type_check_command: "pyright"
  tests: false
  test_command: "uv run python scripts/run_tests.py -x"
  timeout_s: 120
  base_ref: "main"               # base for incremental diff; if it names no commit in the
                                 # repo, the branch checked out in the workdir is used
  cache_enabled: true            # DLP cache also keys on dlp_* policy settings
  allow_bypass: false            # whether the CLI can skip gates
  env_passthrough: []            # extra environment variables for gate commands, by name

  pii_scan: true
  dlp_scan: true
  security_scan: false
  coverage_delta: false
  complexity_check: false
  dead_code_check: false
  comment_quality_check: false
  import_cycle_check: false
  merge_conflict_check: false
  mutation_testing: false
  mutation_command: "uv run mutmut run"
  mutation_threshold: 0.50
  dep_audit: false
  dep_audit_command: "pip-audit"
  large_file_check: false
  large_file_threshold: 500
  migration_reversibility_check: false
  test_expansion: false
  agent_test_mutation: false
  agent_test_mutation_threshold: 0.70
  integration_test_gen: false
  review_rubric: false
  benchmark:
    enabled: false

  intent_verification:
    enabled: false               # LLM-based "did this satisfy intent?"
    model: "google/gemini-3.5-flash-lite"
    block_on_no: true
```

Every field of `QualityGatesConfig` is read from this section; a key the
parser does not know is accepted by the schema and ignored, so
`tests/unit/test_quality_gates.py` pins the parser's keyword list against the
dataclass and fails when a field is added without its parser line.

When `pipeline:` is omitted, Bernstein synthesises one from the booleans
above. To override the order (or insert custom gates), declare an
explicit pipeline:

```yaml
quality_gates:
  pipeline:
    - { name: "lint",       required: true,  condition: "always" }
    - { name: "type_check", required: true,  condition: "python_changed" }
    - { name: "tests",      required: true,  condition: "python_changed" }
    - { name: "no_foo",     required: true,  condition: "any_changed" }  # custom
```

## Observability

Quality endpoints (FastAPI, all in `core/routes/quality.py` and
`file_health.py`):

| Endpoint                              | Returns                                                                  |
| ------------------------------------- | ------------------------------------------------------------------------ |
| `GET /quality`                        | Aggregated success rate, gate pass rate, p50/p90/p99 task duration.     |
| `GET /quality/budget-forecast`        | Forecast of remaining budget given current burn rate.          |
| `GET /quality/trend`                  | Time-series of pass/fail counts.                                |
| `GET /quality/models`                 | Per-model success metrics.                                      |
| `GET /quality/file-health`            | File-level health scores.                          |
| `GET /quality/file-health/flagged`    | Files currently flagged by gates.                                |
| `GET /quality/file-health/{path}`     | Single-file health report.                                      |

On-disk artefacts:

- `.sdd/metrics/quality_gates.jsonl` - one line per gate execution
  (`quality_gates.py`).
- `.sdd/metrics/cascade_chains.jsonl` - one line per cascade chain
  completion (`cascade_router.py`).
- `.sdd/metrics/tasks.jsonl` - task lifecycle events used by behaviour
  anomaly detection.

Trend reads, file-health rollups, and budget forecasts all stream from
these JSONL files; tail them directly when the API is unavailable. See
[Observability overview](../operations/observability-overview.md) for
how these signals integrate with Prometheus, Grafana, and SLOs.

## Code pointers

| Concern                          | File                                                       |
| -------------------------------- | ---------------------------------------------------------- |
| Janitor                          | `src/bernstein/core/quality/janitor.py`                    |
| Gate pipeline structure          | `src/bernstein/core/quality/gate_pipeline.py`              |
| QualityGatesConfig (yaml schema) | `src/bernstein/core/quality/quality_gates.py`              |
| Gate execution                   | `src/bernstein/core/quality/gate_runner.py`                |
| Environment of gate commands     | `src/bernstein/core/quality/gate_env.py`                   |
| Custom gate plugin discovery     | `src/bernstein/core/quality/gate_plugins.py`               |
| Cross-model verifier             | `src/bernstein/core/quality/cross_model_verifier.py`       |
| Quality score scoring            | `src/bernstein/core/quality/quality_score.py`              |
| Review pipeline (LLM review)     | `src/bernstein/core/quality/review_pipeline/`              |
| Cascade router (escalation)      | `src/bernstein/core/routing/cascade_router.py`             |
| Cross-adapter cascade fallback   | `src/bernstein/core/routing/cascade.py`                    |
| Quality HTTP routes              | `src/bernstein/core/routes/quality.py`                     |
| File health routes               | `src/bernstein/core/routes/file_health.py`                 |
