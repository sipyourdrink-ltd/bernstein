---
search:
  boost: 2
---

# Interactive Quickstart Tutorial

Get Bernstein running and orchestrating agents in under 10 minutes.

**What you'll build**: A working multi-agent setup that reads a goal, spawns agents in
isolated git worktrees, and merges verified results back to your branch automatically.

**What you'll need**:
- [ ] Python 3.12 or later
- [ ] Git (any recent version)
- [ ] For this walkthrough, at least one CLI coding agent (Claude Code, Codex, or Gemini - see Step 2)
- [ ] An eligible worker account login or the API key for your chosen agent

Bernstein also supports other adapter types; see the [adapter catalog](../adapters/index.md) for the options beyond CLI agents.

---

## Step 1: Install Bernstein

```bash
# Recommended - uv installs into an isolated tool environment
uv tool install bernstein

# Alternatives
pip install bernstein
pipx install bernstein
```

Verify the install:

```bash
bernstein --version
```

You should see something like:

```
bernstein, version 3.20.0
```

> **If you see "command not found"**: Make sure your tool bin directory is on `$PATH`.
> For uv: `export PATH="$HOME/.local/bin:$PATH"`. For pip: check `pip show -f bernstein`.

---

## Step 2: Check for CLI agents

For this walkthrough, use a CLI coding agent installed separately. Check which ones are available on your system:

```bash
bernstein doctor
```

Example output:

```
Check             Status  Detail        Fix
Adapter: claude   ✗       not in PATH   Install claude CLI - see docs
Adapter: codex    ✗       not in PATH   Install codex CLI - see docs
Adapter: gemini   ✗       not in PATH   Install gemini CLI - see docs
```

You need at least one adapter row to turn ✓ (`doctor` also checks auth, ports,
and your `.sdd` workspace - those stay red until later steps). We recommend
Claude Code for this walkthrough. You can also use another supported coding
assistant. If none are installed, choose one of these commands.

```bash
# Claude Code (Anthropic)
npm install -g @anthropic-ai/claude-code

# Codex (OpenAI)
npm install -g @openai/codex

# Gemini CLI (Google)
npm install -g @google/gemini-cli
```

---

## Step 3: Sign in to your worker

For account access, use the login for your installed worker, such as `claude auth login` or `codex login`. For API billing, set the key for your chosen worker:

```bash
# Claude Code
export ANTHROPIC_API_KEY="sk-ant-..."

# Codex
export OPENAI_API_KEY="sk-..."

# Gemini
export GEMINI_API_KEY="..."
```

Add the export to your shell profile (`~/.zshrc`, `~/.bashrc`) so it persists across sessions.

---

## Step 4: Initialize a project

cd to any git repository (or create one) and initialize Bernstein's state directory:

```bash
cd your-project        # Must be a git repository
bernstein init
```

Expected output:

```
Initialising Bernstein workspace in /path/to/your-project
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

This creates:
- `.sdd/` - file-based state (backlog, logs, metrics, signals)
- `bernstein.yaml` - project configuration

> **No git repository?** Run `git init && git commit --allow-empty -m "init"` first.
> Bernstein requires git for worktree isolation.

---

## Step 5: Run your first orchestration

In `bernstein.yaml`, set your `goal`, `cli`, `model` and `budget`. Select `internal_llm_provider: none` to disable optional internal LLM calls in this one-worker example. If you're on the project's default branch, create a working branch before running the goal. Bernstein merges verified changes back into that branch.

```bash
git switch -c bernstein/first-run  # skip if already on a working branch
bernstein run --worker backend
```

Bernstein will:
1. Start the task server on port 8052
2. Assign the configured goal to the backend worker
3. Spawn agents in isolated git worktrees
4. Monitor agent progress via heartbeats
5. Run quality gates (lint, type-check, tests) on the output
6. Merge verified results back to your branch for review in a pull request

Watch it work in real time:

```bash
# In another terminal - live TUI dashboard
bernstein live

# Or a quick status snapshot
bernstein status
```

`bernstein status` prints a banner, the task counts, and a **Bernstein Agents**
table with one row per running session (session, role, CLI, model, worker,
skills, worker PID, agent PID, runtime), followed by the spend so far.

---

## Step 6: Understand the output

While the task server is running, use `bernstein recap`. After it exits, read the local task journal:

```bash
bernstein recap --archive .sdd/runtime/tasks.jsonl
```

Example output:

```
  Metric          Value
  Total tasks     3
  Completed       3
  Failed          0
  Success rate    100.0%
```

Live recap includes the git diff, quality scores and cost breakdown. The archive reports recorded task outcomes.

Inspect a specific task's changes:

```bash
bernstein diff <task-id>     # Git diff produced by the agent
bernstein trace <task-id>    # Decision trace (which rules fired, what was approved)
bernstein logs tail -a <session-id>  # Agent output for one session
```

---

## Step 7: Run a plan file

For deterministic, repeatable execution, describe your work in a YAML plan file instead
of a natural language goal. Create `plans/hello.yaml`:

```yaml
name: "Hello Bernstein"
description: "A simple two-stage plan"

stages:
  - name: implementation
    steps:
      - goal: "Create src/greeting.py with a greet(name: str) -> str function that returns 'Hello, {name}!'"
        role: backend
        priority: 1
        files: ["src/greeting.py"]
        complexity: low

  - name: tests
    depends_on: [implementation]    # Waits for implementation stage to finish
    steps:
      - goal: "Write pytest tests for the greet() function in tests/test_greeting.py"
        role: qa
        priority: 2
        files: ["tests/test_greeting.py"]
        complexity: low
```

Run it:

```bash
bernstein run plans/hello.yaml
```

The `tests` stage waits for `implementation` to finish. Bernstein manages the dependency
automatically - you do not need to sequence the commands yourself.

---

## Step 8: Check cost and token usage

```bash
bernstein cost
```

Example output:

```
Model   Tasks  Tokens In  Tokens Out  Cost USD  Cost/Task  Avg Duration
claude  2      3,443      1,102       $0.0180   $0.0090    63.0s
TOTAL   2      3,443      1,102       $0.0180
```

Set a per-run budget limit in `bernstein.yaml`:

```yaml
# Spending cap for the run. Accepts "$5", 5, or 5.0.
budget: "$5"
```

For a hard stop that refuses further agent spawns past the cap, pass
`--hard-budget` to `bernstein run` (for example `--hard-budget '$10'`).

---

## Step 9: Open the web dashboard

While Bernstein is running, open the dashboard in your browser:

```
http://127.0.0.1:8052/ui/
```

The dashboard shows:
- Active agents and their current tasks
- Task queue (open, in progress, completed, failed)
- Token usage and cost estimate
- Recent activity timeline
- Agent logs (live streaming)

---

## Step 10: Stop Bernstein

```bash
bernstein stop
```

This gracefully drains in-progress tasks (30-second timeout by default), then shuts down
the task server and all agents.

```bash
bernstein stop --force   # Hard kill without draining
```

---

## What next?

You have a working Bernstein setup. Here are common next steps:

- **Add more adapters**: Run `bernstein integrations list` to see what else is installable
- **Configure model routing**: Set `role_model_policy` in `bernstein.yaml` to use cheaper models for simple tasks
- **Write a plan file**: For real project work, a plan file gives you more control than an inline goal
- **Set up guardrails**: Add `.bernstein/rules.yaml` to control what agents are allowed to do

Useful references:

- [Configuration reference](../operations/CONFIG.md) - full `bernstein.yaml` options
- [Security Hardening Guide](../security/security-hardening.md) - permission modes, sandboxing, audit logging
- [Architecture guide](../architecture/ARCHITECTURE.md) - how the orchestrator, spawner, and janitor work
- [Deployment guide](../operations/deployment-guide.md) - Docker, Kubernetes, CI/CD
- [Cost optimization](../operations/cost-optimization.md) - reduce API spend

---

## Troubleshooting

### "No agents available"

```bash
bernstein doctor    # See which agent CLIs are installed and authenticated
```

Install at least one:

```bash
npm install -g @anthropic-ai/claude-code    # Claude Code
npm install -g @openai/codex               # Codex
```

### "Port 8052 already in use"

Another Bernstein instance is running, or another process has the port:

```bash
lsof -i :8052                    # Find what's using the port
bernstein run --port 8053       # Use a different port
```

### "Task failed: permission denied"

The agent tried to modify a file outside its role's allowed paths. Check which file caused the violation:

```bash
bernstein trace <task-id>   # Shows which permission rule fired
```

Per-role path permissions are built-in defaults (`DEFAULT_ROLE_PERMISSIONS`
in `core/security/permissions.py`); `bernstein.yaml` has no override for them
today.

### "Agent stalled / no heartbeat"

Bernstein detects stalled agents automatically and retries the task. To check status manually:

```bash
bernstein status --mode expert   # Show agent detail, including heartbeats
bernstein agents showcase        # List available agents grouped by role
```

### "bernstein init fails - not a git repository"

```bash
git init
git commit --allow-empty -m "init"
bernstein init
```

### API key errors from the agent

Bernstein passes your shell environment to agents unchanged. Verify the key is set:

```bash
echo $ANTHROPIC_API_KEY    # Should show your key (not empty)
```

If it's empty, set it and restart:

```bash
export ANTHROPIC_API_KEY="sk-ant-..."
bernstein run
```
