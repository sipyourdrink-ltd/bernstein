---
search:
  boost: 2
---

# First run

**What this page does**: Takes you from "Bernstein is installed" to "I just watched
my first orchestrated task complete." About 5 minutes.

**You'll end up with**: A `.sdd/` workspace, a completed orchestrated run, a `bernstein recap`
summary, and your own Ed25519-signed run receipt verified offline.

If `bernstein --version` doesn't work yet, finish the [install page](install.md) first.

---

## Step 1: Pick (and authenticate) one CLI agent for this walkthrough

This walkthrough uses a CLI coding agent; Bernstein also supports other adapter types. See the [adapter catalog](../adapters/index.md) for the other options.

To try Bernstein without a provider account, [run the local demo](#try-the-demo-first-no-api-key-needed).
For your first project run, we recommend Claude Code. You can also use another
supported coding assistant. Install and sign in to the one you choose.

```bash
npm install -g @anthropic-ai/claude-code
claude auth login
```

Check Claude Code's current sign-in with `claude auth status --json`.
Bernstein uses this status during setup and before a run when
`ANTHROPIC_API_KEY` is unset.

For Codex, use the following commands. The example configuration in Step 3
uses Codex with an eligible account.

```bash
npm install -g @openai/codex
codex login
```

If you prefer a different worker, change `cli` and `model` in Step 3 to match it.

- For Gemini CLI, run `npm install -g @google/gemini-cli`.
- For Aider, run `pip install aider-chat`.

For separate API billing, configure the provider key for the worker you selected.

---

## Step 2: Open a project

`cd` into any git repository. If you don't have one, start from scratch:

```bash
mkdir my-first-bernstein && cd my-first-bernstein
git init
git commit --allow-empty -m "init"
```

Bernstein needs a git repo because each coding agent works in its own git worktree.

---

## Step 3: `bernstein init`

```bash
bernstein init
```

Use `bernstein init --wizard` to choose the worker interactively. For Claude Code,
set `cli: claude` and choose a `model` available in your Claude Code session.

Expected output:

```
Created .sdd/config.yaml
Created bernstein.yaml
Created templates/ (default roles & prompts)
Created .gitignore (added .sdd/runtime/)

Done. Next steps:
Project setup: action needed
Working branch: main
Worker: auto  |  Internal planner: openrouter_free
  Create a working branch with git switch -c bernstein/first-run.
  Edit bernstein.yaml: set a goal for bernstein run.
```

This excerpt shows a new repository on `main`. The branch, worker, planner and remaining steps depend on the checkout and configuration. Four things happened:

- **`.sdd/`** - your file-based state directory (backlog, logs, metrics, signals). This is
  the single source of truth. Inspect it, back it up, recover from it.
- **`bernstein.yaml`** - your project config. Set the goal and worker before starting.
- **`templates/`** - the default role prompts, copied in so you can edit them per project.
- **`.gitignore`** - created or appended to, so `.sdd/runtime/` stays out of git.

A minimal `bernstein.yaml` looks like:

```yaml
goal: "Add a hello() function to src/greeting.py that returns Hello, world!"
cli: codex                      # choose the worker you installed and signed in to
model: gpt-6.2-sol              # use a model available in your signed-in Codex CLI
internal_llm_provider: none     # leave optional internal LLM calls disabled
```

Before running this example, open `codex` and use `/model` to confirm that the
configured model is available to your account. Replace `model` with an available
model ID if needed; see the [Codex model guide](https://developers.openai.com/codex/models/).
Real worker calls consume your provider's quota or incur its charges. Bernstein's
recorded spend can be incomplete for models without pricing metadata, so it is
not a guarantee of a provider spending limit.

`cli` selects the installed coding agent used for worker tasks. The separate
`internal_llm_provider` setting configures Bernstein's internal LLM calls, such as
planning and reviews; `internal_llm_model` selects the model for those calls.
These internal settings do not select the worker adapter or replace `cli`.

---

## Step 4: Run your first goal

Run `bernstein doctor` to check your agent setup. Its `Project setup` section reports the current checkout and selected configuration. In `doctor --json`, the optional `project_setup` object has `version` (1), `ready` (boolean), `branch`, `worker`, and `planner` (strings or null), and `next_steps` (a list of actions). Installation checks have their own results. If you're on the project's
default branch, create and switch to a working branch before running the goal.
Bernstein merges verified changes into the branch you start from and refuses
merge-capable runs from the default branch.

```bash
git switch -c bernstein/first-run  # skip if already on a working branch
bernstein run --worker backend
```

What happens:

1. Bernstein starts the task server on port 8052.
2. The configured goal becomes one task for the backend worker.
3. An agent spawns in an isolated git worktree.
4. The janitor runs quality gates (lint, type-check, tests) on the agent's output.
5. Verified work merges back to your branch. Review it with `git diff <default-branch>...HEAD` and open a pull request when you want to merge it.

You'll see a live TUI in your terminal. Wait for it to finish - usually under 3 minutes
for a simple goal.

---

## Step 5: Watch progress (optional, in another terminal)

```bash
bernstein status     # one-shot snapshot
bernstein live       # full TUI dashboard (attach to a running session)
```

While `bernstein run` is active, its task server already mounts the browser dashboard at `http://127.0.0.1:8052/ui/` (do not start `bernstein gui serve` on the same port concurrently; `bernstein gui serve` is for inspecting a workspace when no run is active).

`bernstein status` prints a banner, the task counts, and a **Bernstein Agents**
table with one row per running session — session, role, CLI, model, worker,
skills, worker PID, agent PID and runtime — followed by the spend so far. Use
`bernstein status --json` when you want a shape to parse rather than to read.

---

## Step 6: See what happened

While the server is running, use `bernstein recap` for its current totals. After it exits, read the local completion journal:

```bash
bernstein recap --archive .sdd/runtime/tasks.jsonl
```

```
  Metric        Value
  Total tasks   1
  Completed     1
  Failed        0
  Success rate  100.0%
```

The local journal supplies the task totals. With a running server, `bernstein recap` also reports the git diff, quality scores and cost breakdown.

The summary card also reports a **Model routing savings** number when the
cascade router downgraded any task off Opus - see
[run savings summary](../operations/cost-optimization.md#run-savings-summary)
for how it is computed and what the caveats are.

Inspect a specific task:

```bash
bernstein diff <task-id>     # the git diff the agent produced
bernstein trace <task-id>    # which decisions fired and why
bernstein logs tail -a <session-id>  # agent stdout for one session
```

---

## Step 7: Verify your own run receipt offline

Every run records its replay journal under `.sdd/runs/<run-id>/journal.jsonl`. Sign a portable
Ed25519 receipt for your run and verify it offline with the pinned public key:

```bash
ls .sdd/runs/                                   # find your <run-id>
openssl genpkey -algorithm ED25519 -out run.key \
    && openssl pkey -in run.key -pubout -out run.pub
bernstein verify run <run-id> --signing-key-path run.key
bernstein verify receipt .sdd/runs/<run-id>/run-receipt.json --public-key run.pub
```

`bernstein verify receipt` prints `OK (provenance: pinned key)` and exits `0`. To prove tamper
detection, copy the receipt, edit a field inside the copy (for example, an entry in the embedded
journal), and re-run `bernstein verify receipt` against the modified copy — it exits `2` with
`TAMPER DETECTED` (and names the first divergent journal step when a journal entry was altered).

---

## Try the demo first (no API key needed)

> **Preview:** Windows native verification is still pending. The recorded
> `UnicodeEncodeError` on legacy code-page consoles needs a native end-to-end
> check; the Linux mock demo does not validate that platform. See the
> [feature matrix](../reference/FEATURE_MATRIX.md) for the remaining limitations.

If you do not have an API key or CLI agent set up, run the zero-config demo instead. It creates a
temp Flask app with 4 intentional bugs and runs **mock** agents to fix them — no external provider
calls.

```bash
bernstein demo
```

Use `bernstein demo --dry-run` to preview the plan without starting agents.
Only use `bernstein demo --real` if you want to run an authenticated CLI
agent and accept any provider charges.

### Local run with a verified result

This recipe was checked with Bernstein 4.1.0 on macOS ARM64 and Python 3.12.
Use an environment with Git and an OpenSSL CLI that supports Ed25519. For an
isolated install of the same version, use `uv tool install 'bernstein==4.1.0'`.
Confirm the active version with `bernstein --version`.

1. Run `bernstein demo` from a scratch directory. Wait for exit code 0 and
   `Bugs fixed 4 / 4`. If any task is unresolved, use the failure summary below
   before continuing.
2. Copy the printed `cd` command to enter the generated project. Run the
   printed `openssl` commands to make a demo signing key and its public key.
   Keep the private key local.
3. Run the printed `bernstein verify run` command to write
   `.sdd/runs/<run-id>/run-receipt.json`. Run the printed
   `bernstein verify receipt` command with the public key. The check passes
   when it exits 0 with `OK (provenance: pinned key)`.
4. To hand off the result, send the receipt and share the trusted public key
   through an independently verified channel. The recipient can run the same
   receipt verification offline. If verification fails, treat the handoff as
   incomplete.

The demo has everything this recipe needs. For a separate exercise, see the
[Yople catalog ZIP](https://github.com/sipyourdrink-ltd/yople/releases/tag/v1.7.0)
or the [Roplu CLI wheel and offline kit](https://github.com/sipyourdrink-ltd/roplu/releases/tag/v0.4.0).

Summary and exit contract:

- **Complete run (`done >= total` and `failed == 0`)**: the summary prints `Bugs fixed` in green,
  shows `Fixed <done> bugs in <elapsed>.`, and exits `0`.
- **Partial or failed run (`failed > 0` or `done < total`)**: the summary highlights `Bugs fixed` in
  yellow (along with `Tasks failed` or `Task server: unreachable - counts unread` when applicable),
  prints `Fixed <done> of <total> bugs in <elapsed> (<failed> unresolved).`, and exits non-zero.
- **Audit-trail hints**: `bernstein audit verify --merkle-only` is suggested only when `.sdd/audit/`
  contains `.jsonl` audit events and Merkle seal files; otherwise the summary tells you either to
  seal existing `.jsonl` events (`bernstein audit seal` then `bernstein audit verify --merkle-only`)
  or to enable auditing with `BERNSTEIN_AUDIT=1`.

This is the fastest way to see the orchestrator move tasks through the lifecycle and produce an
offline-verifiable receipt without configuring a provider.

> **If startup times out:** a cold run can exceed the task-server readiness
> budget and exit 1 (tracked from
> [#3825](https://github.com/sipyourdrink-ltd/bernstein/issues/3825)). Read the
> reported startup error and retry after any previous process has stopped.
> If the failure repeats, inspect the logs before trying again; startup time
> depends on the environment.

---

## Common first-run errors

- **Installation**. If `bernstein --version` fails, complete the [install guide](install.md).
- **Worker**. If the worker is missing, install the CLI named by `cli`. If it is installed but the login check fails, sign in to that worker and rerun `bernstein doctor`.
- **Planner**. If you enabled an internal planner, check its own provider configuration. For the single-worker example above, leave it disabled.
- **Branch**. Create a working branch from a committed checkout. A fresh repository needs an initial commit. With a detached HEAD, create a branch for the resulting changes.
- **Run failure**. If setup passes but a task fails, inspect its status with `bernstein recap --archive .sdd/runtime/tasks.jsonl` and read the session output with `bernstein logs tail -a <session-id>`.

### `No agents available`

`bernstein doctor` shows every `Adapter:` row red, or `bernstein run` exits `1`
before cost estimation or plan confirmation with `Error: No CLI agents found`
(pointing to `bernstein demo`). Install at least one CLI agent (Step 1) and run
its login flow (or run `bernstein demo` for simulated mock agents). Then:

```bash
bernstein agents discover    # rescan agent-role catalogs
bernstein doctor             # confirm adapters + auth are green
```

### `Port 8052 already in use`

Another Bernstein session is still running, or the port is taken:

```bash
bernstein stop --force                   # kill stuck session
bernstein run --goal "..." --port 8053   # use a different port
```

### `bernstein init fails - not a git repository`

```bash
git init && git commit --allow-empty -m "init"
bernstein init
```

### Agent stalls or no output

```bash
bernstein logs tail -f                   # follow live output
bernstein stop --timeout 3               # short-timeout drain
bernstein doctor --fix                   # clear stale locks
```

Most stalls trace back to a missing API key or an expired auth token. `bernstein doctor`
will name the agent that's failing.

---

## Stop cleanly

```bash
bernstein stop          # graceful drain, default 30s
bernstein stop --force  # hard kill, no drain
```

`stop` writes a SHUTDOWN signal under `.sdd/runtime/signals/` so agents finish their
current subtask and persist state before exiting.

---

## Next

You have a working Bernstein loop. Common next stops:

- **[Quickstart tutorial](quickstart-tutorial.md)** - same flow expanded to 10 steps,
  with cost tracking, plan files, and a web dashboard walkthrough.
- **[Configuration reference](../operations/CONFIG.md)** - every `bernstein.yaml` option,
  env vars, and `role_model_policy` for cheaper models on simple tasks.
- **[Architecture overview](../architecture/ARCHITECTURE.md)** - manager / janitor /
  spawner, deterministic scheduling, the `.sdd/` contract.
- **[Cost optimization](../operations/cost-optimization.md)** - mix cheap and heavy models,
  set per-run budgets, cache prompts.
