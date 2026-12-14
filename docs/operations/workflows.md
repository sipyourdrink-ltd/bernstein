# Workflow manifests

**How do I chain agent and shell steps into a repeatable pipeline without
writing a plan YAML by hand each time?**

`bernstein workflow` runs declarative YAML manifests: a small DAG of
`agent` and `command` nodes with dependencies, optional retry loops, and
a `{goal}` placeholder substituted at run time. Two schema flavours are
auto-detected from the same command group - the current YAML manifest
(`nodes:` as a list) and a legacy conditional DAG DSL (`phases:` +
`nodes:` as a mapping) kept for backward compatibility.

---

## TL;DR

| Command | Does |
|---|---|
| `bernstein workflow list` | List bundled + project + user manifests. |
| `bernstein workflow run <name> -g "<goal>"` | Execute a manifest. |
| `bernstein workflow run <name> --dry-run` | Print the execution plan only. |
| `bernstein workflow validate <file>` | Validate a manifest (either schema). |
| `bernstein workflow init <name>` | Scaffold a new manifest. |
| `bernstein workflow show <name>` | Inspect a legacy DSL file's phases/edges. |
| `bernstein workflow resume <run_id> -g "<original goal>"` | Resume an interrupted workflow run with its original goal. |

Manifests resolve from three places, project-local wins:

1. `<project>/.bernstein/workflows/*.yaml`
2. `~/.bernstein/workflows/*.yaml`
3. Bundled `templates/workflows/*.yaml`

---

## Writing a manifest

```yaml
name: idea-to-pr
description: "Take a goal from idea to merged PR."
version: "1.0.0"

nodes:
  - id: research
    agent: manager
    prompt: "Research the goal: {goal}"

  - id: plan
    depends_on: [research]
    agent: architect
    prompt: "Turn the research brief into a concrete plan for: {goal}"

  - id: implement
    depends_on: [plan]
    agent: backend
    prompt: "Carry out the plan for: {goal}"
    fresh_context: true
    timeout_seconds: 3600

  - id: tests
    depends_on: [implement]
    command: "pytest -x -q"
    timeout_seconds: 1800
```

Node fields (`core/workflows/workflow_spec.py`, `WorkflowNode`):

| Field | Meaning |
|---|---|
| `id` | Slug-shaped, unique within the manifest. |
| `depends_on` | Ids that must finish before this node starts. |
| `command` | Bash command (mutually exclusive with `agent`). |
| `agent` | Role/spec name that dispatches through `AgentSpawner` (requires `prompt`). |
| `prompt` | Prompt body; `{goal}` is substituted from `run(goal=...)`. |
| `loop` | `{until: "<bash predicate>", max_iterations: N}` - re-fires the node until the predicate exits 0 or the cap is hit. |
| `fresh_context` | Agent nodes only: no session carryover between loop iterations. |
| `always_run` | Run this node as a cleanup/teardown step even if an earlier node failed and aborted the run (command-node failures and agent spawn failures; agent-node completion gating is tracked in #6639). A failed run still reports failure even when an `always_run` node succeeds. |
| `timeout_seconds` | Per-iteration wall-clock cap (1-86400, default set in `workflow_spec.py`). |
| `interactive` | **Rejected at load time** - see [Limitations](#limitations). |

### Bundled workflows

Fifteen stock manifests ship under `templates/workflows/` (packaged into the wheel under `bernstein/_default_templates/workflows/`):

| Workflow | Intended use |
|---|---|
| `idea-to-pr.yaml` | End-to-end feature delivery: research, plan, implement, test, and open a PR. |
| `refactor-with-tests.yaml` | Target a module, refactor safely, and loop on tests until green. |
| `hot-fix.yaml` | Reproduce a production defect, patch, regression-test, and ship a hotfix. |
| `doc-update.yaml` | Audit and update project documentation against recent code changes. |
| `security-review.yaml` | Static-scan, triage, patch, and adversary-review security findings. |
| `dependency-bump.yaml` | Bump locked dependencies, run the test suite, and loop on flake fixes. |
| `audit-evidence-pack.yaml` | Collect audit logs, SBOM/provenance, and eval results into a verified evidence pack. |
| `incident-postmortem.yaml` | Triage an incident, land a regression-tested guardrail, and write the postmortem. |
| `release-readiness.yaml` | Pre-release audit across changelog fragments, dependency health, and smoke tests. |
| `deprecation-rollout.yaml` | Phased deprecation rollout: warn, migrate callers, verify zero usage, and remove the shim. |
| `ai-governance-gate.yaml` | Audit an agentic workflow against OWASP Agentic Top 10, eval stability, and ISO 42001 controls. |
| `zero-downtime-migration.yaml` | Design, implement, and verify an expand-backfill-contract migration with rehearsed rollback. |
| `finops-spend-audit.yaml` | Attribute cloud and LLM token spend, rightsize model routing, and verify quality floors. |
| `disaster-recovery-drill.yaml` | Rehearse isolated backup restore, measure RTO/RPO, verify integrity, and run sandbox teardown (`always_run: true` on command/spawn failures; use `.bernstein/workflows/disaster-recovery-drill.yaml` or `command:` nodes for accepted-completion gating while #6639 is open). |
| `mcp-plugin-vetting.yaml` | Vet a third-party MCP server or agent plugin for supply-chain, permission, and injection safety. |

## Running

```bash
bernstein workflow run idea-to-pr -g "Add JWT auth"
bernstein workflow run ./templates/workflows/refactor-with-tests.yaml
bernstein workflow run idea-to-pr --dry-run   # print topological layers, don't execute
```

The runner (`core/workflows/workflow_runner.py`, `WorkflowRunner`)
executes the manifest as a topological DAG: every layer of nodes whose
dependencies are satisfied runs concurrently via a thread pool.
Agent-typed nodes dispatch through the existing `AgentSpawner`;
command-typed nodes shell out with `subprocess.run`. Each node's
terminal status is one of `success`, `failed`, or `skipped`. A node is
skipped when its own `when` predicate is false, or when an upstream
dependency failed. Once any node fails, the run aborts: every node in a
later layer is skipped and nothing in it is dispatched — even on a branch
that did not fail — unless that node sets `always_run: true` for
cleanup/teardown. `always_run: true` triggers on command-node failures
and agent dispatch/spawn failures; because agent nodes currently record
success on spawn without waiting for verified completion (see
[Resuming workflows](#resuming-workflows) and #6639), use `command:`
nodes or the task-store-backed conditional DAG
(`.bernstein/workflows/disaster-recovery-drill.yaml`) when teardown must
gate on accepted task outcomes. An `always_run` node still cannot turn
an aborted run into a success, and downstream non-`always_run` nodes
remain skipped. A node with `loop:` re-fires until
its `until` bash predicate exits `0` or `max_iterations` is reached, at
which point the node records a failure if its predicate still has not passed.

`bernstein workflow run` exits non-zero if any node ends up `failed`.

## Resuming workflows

Agent dispatch currently does not wait for verified completion before releasing
dependent nodes. The [completion boundary proposal](../architecture/workflow-agent-completion-proposal.md)
records the unresolved execution and resume guarantees tracked in #6639.

Workflow runs can be resumed after interruption (Ctrl+C, crash, kill) using:

```bash
bernstein workflow run idea-to-pr -g "Add JWT auth"  # prints run_id
bernstein workflow resume <run_id> -g "Add JWT auth"
bernstein workflow resume <run_id> -m ./my-flow.yaml -g "Add JWT auth"
```

When a checkpoint has a goal digest, pass the exact original `-g` value on
resume, including when supplying `-m`. The checkpoint stores a SHA-256 digest
of the original UTF-8 input. Whitespace and Unicode spelling are significant.
For an originally empty goal, omit `-g` or pass `-g ""`. A mismatch stops the
run before any node or condition executes.

Older checkpoints lack a goal digest. They can resume with `-g` omitted when
no remaining agent prompt can use `{goal}`. A pending conditional prompt can
still run. If the original goal cannot be verified for a reachable prompt,
review the retained results and start a new run.

The resume command:
- Validates that the provided manifest matches the one used at run start via spec digest
- Loads persisted state from `runs/<run_id>/` under the workflow working directory
- Skips already-completed nodes
- Continues execution from the first non-completed node
- Preserves the original total iteration limit when resuming a command loop

Direct `bernstein workflow run` and `bernstein workflow resume` use the
current working directory. A caller that configures
`WorkflowRunner(workdir=...)` uses that directory as the base. Each
`runs/<run_id>/` directory contains:

- `spec_snapshot.json` - state format `version`, `spec_name`, `spec_version`,
  `spec_digest`, `node_ids`, `source` (manifest path or name), and, for new
  runs, `goal_digest`. The goal binding contains only the digest
- `<node_id>.node.json` - checkpoint for each completed node
- `<node_id>.loop.json` - progress for a command loop, including the current iteration and its last durable decision
- `command_loops.json` - tracks command-loop initialization for the manifest. The runner marks it active before any workflow effect can start.
- `run_complete.json` - sentinel written when the run finishes

If node checkpoints survive but `spec_snapshot.json` is missing, restore the
original snapshot before resuming. You can also review the retained results and
start a new run with a new run ID.

**Spec digest validation**: On resume, the runner computes a digest of the
provided manifest and compares it to the one recorded at run start. A mismatch
is refused to prevent executing different manifests with the same run ID.

A command loop checkpoints its outer `when` decision, each successful command,
and the decision made by `until`. Resuming continues at the next unstarted
step. The original `max_iterations` applies across all starts and resumes.
A successful stop, a command failure, a predicate timeout or exhaustion retains
its outcome even if interruption preceded the ordinary terminal node checkpoint.

If the workspace trust check refuses a predicate before dispatch, the runner
preserves the previous checkpoint. Once the workflow can dispatch effects,
a missing command-loop checkpoint or a started effect without a saved outcome
stops both runner entry points before another node can execute. Review the
external effects and retained results before starting a new run.

An interrupted initialization can recreate missing loop checkpoints while
the initialization marker still establishes that dispatch was impossible.
Older runs with no loop checkpoint require the same review even if an earlier
node has no checkpoint. A completed node’s ordinary checkpoint remains
authoritative.

## Validating and inspecting

```bash
bernstein workflow validate templates/workflows/idea-to-pr.yaml
bernstein workflow list
bernstein workflow list --bundled-only
bernstein workflow init my-flow
bernstein workflow init my-flow --target ~/workflows/my-flow.yaml --force
```

`validate` sniffs the file structurally: `phases:` at the top level
means legacy DSL, a top-level `nodes:` list means the current manifest
schema. The non-matching path imports no schema, so a malformed DSL file
can't crash the manifest validator or vice versa. `init` scaffolds a
blank manifest and round-trips it through the parser before writing, so
the scaffold can never fail its own `validate`.

## Command timeouts and process cleanup

Command-typed nodes run inside an isolated process group on POSIX
(`start_new_session=True`) and a `WindowsJobObject` / process-tree
wrapper on Windows. Output streams (`stdout` and `stderr`) are drained
by non-blocking cancellable readers with a 4 MiB per-stream retention
cap, and pipe EOF is awaited before `proc.wait()` so an exited POSIX
session leader stays as a kernel-pinned zombie across the entire
`timeout_seconds` window when descendants inherit pipes. When
`timeout_seconds` expires or the runner receives `KeyboardInterrupt`
(including signalling active worker threads in multi-node parallel
layers via the runner's cancellation event):

1. **Graceful stop first:** the runner delivers `SIGTERM` to the owned
   process group while the leader still pins the group ID (or requests
   graceful Windows tree stop) and polls while reaping the direct shell
   child (`proc.poll()`).
2. **Force escalation:** if any descendant remains alive past the grace
   window, the runner escalates to `SIGKILL` on POSIX or
   `TerminateJobObject` on an assigned `WindowsJobObject` and polls OS
   observations (`ESRCH` on the POSIX process group, or
   `QueryInformationJobObject` `ActiveProcesses == 0` on Windows).
3. **Confirmed vs unconfirmed termination:** `NodeExecution.cleanup_confirmed`
   (mirrored into `<node_id>.node.json` and `workflow.node_finish`,
   `workflow.command_timeout_reap`, and `workflow.command_interrupt_reap`
   audit events) is `True` only when **both** OS group/job exit **and**
   pipe EOF were observed. If a detached survivor keeps pipes open, if
   Windows Job Object attachment failed before wrapper exit, or if
   surviving processes cannot be confirmed dead, reader threads cancel
   cleanly and close their read descriptors, `cleanup_confirmed` is
   `False`, downstream `always_run` nodes are skipped, and
   `bernstein workflow resume` refuses re-entry fail-closed (including
   on malformed or tampered cleanup fields).

## Legacy DSL

`bernstein workflow show <name>` inspects the older conditional-DAG DSL
(`core/planning/workflow_dsl.py`): nodes are keyed by id under a mapping
(not a list), grouped into named `phases:` with `allowed_roles` and
optional `requires_approval`, and edges may carry guard conditions. DSL
files live under `.bernstein/workflows/` and are matched by name only
(no bundled or user-home search path). `workflow list` picks up DSL
files from the same project directory as a best-effort secondary scan;
`workflow validate` and `workflow show` both work against them
directly. New manifests should use the YAML schema above - the DSL path
exists for files written before the YAML manifest schema landed.

Each node's role must be in its phase's `allowed_roles` list when the list
is nonempty. A node can also declare an [artifact contract](artifacts.md)
under `artifact_spec`. The loader validates the block, and the materialized
task inherits the kind, workdir-relative output path, and any criteria.
Omitting the block uses the default `code_diff` contract.

## Limitations

- **`interactive: true` is not implemented.** A node with `interactive`
  set is rejected at *load* time with a validation error referencing
  ticket #1110, before any upstream node runs. The runner also carries a
  defence-in-depth `NotImplementedError` for out-of-band loaders that
  bypass the validator. There is currently no human-approval gate inside
  a workflow run.
- **No per-node adapter/model routing.** Nodes inherit the orchestrator's
  default adapter and model (`bernstein.yaml` top-level `cli:` + role
  policy). To pin a different CLI or model for one step, lift the
  manifest into a plan YAML and use per-step routing instead - see
  [Per-step CLI and model routing](../workflows/per-step-routing.md).
- **Bash-only loop predicates and command nodes.** There is no built-in
  retry/backoff policy beyond `loop.max_iterations`, and command nodes
  have no sandboxing beyond the orchestrator's own worktree isolation.

## Source

- `src/bernstein/cli/commands/workflow_cmd.py` - CLI group.
- `src/bernstein/core/workflows/workflow_spec.py` - manifest schema, discovery, resolution.
- `src/bernstein/core/workflows/workflow_runner.py` - DAG execution.
- `src/bernstein/core/planning/workflow_dsl.py` - legacy conditional DAG DSL.
- `templates/workflows/` - bundled manifests.
