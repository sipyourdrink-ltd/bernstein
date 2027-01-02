---
search:
  boost: 2
---

# Troubleshooting Guide

Comprehensive reference for diagnosing and resolving Bernstein failures.
Each entry follows the pattern: symptom, cause, diagnosis, resolution.

**Jump to a failure mode:**
1. [Adapter Not Found](#1-adapter-not-found)
2. [CLI Binary Not in PATH](#2-cli-binary-not-in-path)
3. [API Key Not Set](#3-api-key-not-set)
4. [Rate Limiting / Provider Throttling](#4-rate-limiting-provider-throttling)
5. [Budget Exceeded](#5-budget-exceeded)
6. [Permission Denied on Agent Spawn](#6-permission-denied-on-agent-spawn)
7. [Task Server Unreachable](#7-task-server-unreachable)
8. [Worktree Corruption](#8-worktree-corruption)
9. [Merge Conflicts After Agent Completion](#9-merge-conflicts-after-agent-completion)
10. [Config File Errors (bernstein.yaml)](#10-config-file-errors-bernsteinyaml)
11. [MCP Server Connection Failures](#11-mcp-server-connection-failures)
12. [Agent Timeout (Watchdog Kill)](#12-agent-timeout-watchdog-kill)
13. [Orphaned Tasks (Agent Crash Mid-Task)](#13-orphaned-tasks-agent-crash-mid-task)
14. [Dependency Deadlock (Blocked Tasks)](#14-dependency-deadlock-blocked-tasks)
15. [Spawn Failure (Fast Exit Detection)](#15-spawn-failure-fast-exit-detection)
16. [Stale PID Files](#16-stale-pid-files)
17. [JSONL State File Corruption](#17-jsonl-state-file-corruption)
18. [Template Rendering Failure](#18-template-rendering-failure)
19. [Container Isolation Failures](#19-container-isolation-failures)
20. [Plan YAML Parse Errors](#20-plan-yaml-parse-errors)

---

## 1. Adapter Not Found

**Symptom:** `ValueError: Unknown adapter 'foo'. Available: aider, amp, claude, ...`

**Cause:** The `cli` field in `bernstein.yaml` or the `--cli` flag specifies an adapter name that is not registered. Typos are the most common cause.

**Diagnosis:**
```bash
bernstein agents   # lists all registered adapters
```
Check your `bernstein.yaml`:
```yaml
cli: claude   # must match a registered name exactly
```

**Resolution:**
- Use a registered adapter name; run `bernstein integrations list` (one line per adapter) to see the built-in set.
- For third-party adapters, ensure the package exposes a `bernstein.adapters` entry point and is installed in the same virtualenv.
- For arbitrary CLIs, use `cli: generic` with `cli_command`, `prompt_flag`, and `model_flag` settings.

### 1a. `FATAL: no adapter configured`

**Symptom:** `bernstein -g "<goal>"` exits `1` immediately with `FATAL: no adapter configured. Bernstein does not default to Claude ...`. No task server or watchdog is left running.

**Cause:** Bernstein never falls back to a default adapter, because that would spend a provider's tokens nobody asked it to. An inline goal carries no seed file, so the adapter has to come from one of three places, and none of them is present:

| Source | Lives in |
|--------|----------|
| `--cli <adapter>` | the single invocation |
| `BERNSTEIN_ADAPTER` | the current shell |
| `cli:` in `bernstein.yaml` | the project directory |

Each one stays behind when you start a run in a fresh checkout or worktree, which is why a new directory is where this shows up first.

**Resolution:** supply any one of the three, for example `bernstein -g "<goal>" --cli codex`. `bernstein integrations list --installed` shows which adapters resolve on this machine.

**Why it exits instead of retrying:** a missing adapter is a configuration error. The next launch would read the same flags, environment and seed and fail the same way, so nothing is retried. Before this was fixed the run reported success and the recovery watchdog relaunched the failing orchestrator every ~5 seconds ([#6126](https://github.com/sipyourdrink-ltd/bernstein/issues/6126)). If the orchestrator subprocess still reaches this failure through another launch path, it writes `.sdd/runtime/spawner-deliberate-stop` (reason `no-adapter-configured`, or `adapter-not-found` when the named adapter does not resolve) so the watchdog stands down, and the next run clears that marker.

---

## 2. CLI Binary Not in PATH

**Symptom:** `RuntimeError: claude not found in PATH` (or `codex`, `gemini`, `aider`, etc.)

**Cause:** The adapter tries to `subprocess.Popen(["claude", ...])` and the binary does not exist on `$PATH`.

**Diagnosis:**
```bash
which claude      # should print a path
claude --version  # should print version info
```

**Resolution:**
- Install the CLI: `npm install -g @anthropic-ai/claude-code` (Claude), `npm install -g @openai/codex` (Codex), `pip install aider-chat` (Aider), etc.
- If installed but not on PATH, add its directory: `export PATH="$HOME/.npm-global/bin:$PATH"`.
- If running inside a virtualenv or container, ensure the binary is available in that environment.

### 2a. Windows: `.cmd`/`.bat` shim not found (nvm-windows)

**Symptom:** `bernstein-worker: command not found: codex` (exit 127) on Windows, even though `where.exe codex` and `python -c "import shutil; print(shutil.which('codex'))"` both resolve `C:\...\codex.cmd`.

**Cause:** Node version managers such as nvm-windows install the Codex/Claude/Gemini CLIs as batch shims (`codex.cmd`), not real `.exe` files. `CreateProcess` (what `subprocess.Popen` calls without a shell) does not consult `PATHEXT` for `argv[0]`, so a bare `codex` never resolves the `.cmd`, and even a full path to a `.cmd` cannot be launched directly.

**Resolution:** Bernstein now resolves the bare name via `shutil.which` and, on Windows, routes a resolved `.cmd`/`.bat` shim through `cmd.exe /c` automatically. Ensure `PATHEXT` is present in your environment (it is passed through to spawned agents). No manual action is needed on current versions; if you see this on an older build, upgrade Bernstein.

### 2b. Windows: long prompt fails silently through a `.cmd`/`.bat` shim

**Symptom:** On Windows, a task with a large prompt (roughly 8000+ characters) spawns and exits almost immediately with no useful output; Bernstein treats it as an agent that started and produced no work.

**Cause:** Routing a resolved `.cmd`/`.bat` shim through `cmd.exe /c` (see 2a) makes the *whole* command line subject to cmd.exe's own ~8191-character internal line buffer -- a much smaller limit than the ~32767 characters `CreateProcess` itself allows. A long prompt passed as a command-line argument can push the line past that buffer; cmd.exe then refuses the launch with `The command line is too long.` before the adapter binary starts.

**Resolution:** For the `claude` adapter, Bernstein now writes an oversized prompt to a file under `.sdd/runtime/prompts/` and pipes it to the CLI's stdin instead of passing it on the command line, so the shim's command line stays under cmd.exe's limit regardless of prompt size. No manual action is needed. Other adapters whose CLI is not yet confirmed to accept a stdin-piped prompt still fail the same way on an oversized prompt; installing the CLI's native `.exe` build (bypassing the Node version manager's `.cmd` shim) avoids the cmd.exe hop entirely.

---

## 3. API Key Not Set

**Symptom:** Adapter logs a warning like `ClaudeCodeAdapter: ANTHROPIC_API_KEY is not set` and the spawned process exits immediately with a non-zero code.

**Cause:** Each adapter requires provider-specific environment variables. The adapter forwards only allow-listed keys via `build_filtered_env()`.

**Diagnosis:**
```bash
# Check which keys are set:
env | grep -E 'ANTHROPIC|OPENAI|GOOGLE|GEMINI'
```

**Resolution:**
| Adapter | Required env vars |
|---------|-------------------|
| `claude` | `ANTHROPIC_API_KEY` |
| `codex` | `OPENAI_API_KEY` |
| `gemini` | `GOOGLE_API_KEY` or `GEMINI_API_KEY` |
| `aider` | `ANTHROPIC_API_KEY` and/or `OPENAI_API_KEY` |
| `amp` | `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` (+optional `SRC_ENDPOINT`, `SRC_ACCESS_TOKEN`) |
| `qwen` | Depends on provider: `OPENROUTER_API_KEY_PAID`, `TOGETHERAI_USER_KEY`, etc. |
| `cody` | `SRC_ACCESS_TOKEN`, `SRC_ENDPOINT` |
| `ollama` | None (local), but needs `aider` and `ollama` installed |
| `opencode` | Provider-specific: `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, etc. |
| `kiro` | `KIRO_API_KEY` or `~/.kiro` auth |
| `kilo` | `KILO_API_KEY` or `~/.kilo/` OAuth |
| `tabby` | `TABBY_SERVER_URL` (default: `http://127.0.0.1:8080`) |
| `cursor` | OAuth via `~/.cursor/` (no env var needed) |

Set them in your shell profile or a `.env` file loaded before `bernstein run`.

---

## 4. Rate Limiting / Provider Throttling

**Symptom:** Agents exit immediately. Logs contain `"rate limit"`, `"429"`, `"you've hit your limit"`, or `"quota exceeded"`. The orchestrator raises `RateLimitError`.

**Cause:** The API provider is throttling requests. Claude Code is particularly aggressive about account-level limits. The `ClaudeCodeAdapter.is_rate_limited()` probes for this and blocks spawns for 5 minutes when detected.

**Diagnosis:**
```bash
# Check agent log for rate-limit signals:
grep -i "rate limit\|429\|hit your limit\|resets" .sdd/runtime/*.log
```

**Resolution:**
- Wait for the cooldown. The adapter auto-blocks spawns for `_RATE_LIMIT_COOLDOWN` (300s).
- Reduce concurrency: lower `max_agents` in `bernstein.yaml`.
- Switch to a higher-tier plan or add a second provider.
- Use the `TierAwareRouter` to balance across multiple providers (Claude + Codex + Gemini).
- For batch-eligible tasks, set `batch_eligible: true` to route to provider batch APIs at reduced cost.

### 4a. Healthy worker killed as a false-positive rate-limit hit

**Symptom:** A worker that was making normal progress gets killed and the
run falls back to a more expensive sticky provider, even though the
provider dashboard shows no throttling. `.sdd/runtime/*.log` shows a
`_scan_log_for_patterns: matched RISKY pattern ...` line pointing at a
structured `tool_call`/`tool_result` JSON line, a `"max_tokens": ...`
manifest dump, or a `"timeout": <n>` tool argument.

**Cause:** `core/observability/rate_limit_tracker.py`'s log-scanning
classifier (`_scan_log_for_patterns`) infers 429/throttle events from raw
agent subprocess output. Bare substrings (`"413"`, `"429"`, `"401"`,
`"403"`, `"504"`) and generic English words (`timeout`, `rate limit`,
`unauthorized`, ...) previously matched anywhere in the log tail,
including inside an agent's own JSON tool traffic where those tokens
carry zero relation to a real provider error (byte counts, arg names,
target-repo code being read). Fixed 2026-07-02 (#2183): structured
`tool_call`/`tool_result`/`heartbeat` lines are now skipped entirely, and
every remaining risky bare token/word only counts as a match when it
appears on a line that also carries explicit error context
(`error|status|http|code|exception|failed|failure|traceback`, matched
with a word boundary via `_ERROR_CONTEXT_RE`).

**Diagnosis:**
```bash
# Every classifier match is logged with the matched line - one read
# tells you whether it was a real provider error or a data false-positive.
grep "_scan_log_for_patterns: matched" .sdd/runtime/*.log
```

**Resolution:**
- If the matched line is agent-produced data (tool JSON, code being
  read) rather than a real HTTP/provider error, it's a classifier gap -
  file an issue with the matched line so the pattern/context list can be
  tightened further.
- No operator action needed for the fixed patterns above; upgrade to a
  release containing #2183 if you're still seeing this on unrelated data
  lines.

---

## 5. Budget Exceeded

**Symptom:** Tasks stop being scheduled. Logs show `"budget exceeded"` or the orchestrator enters read-only mode.

**Cause:** The `budget_usd` cap in `bernstein.yaml` has been hit. The `RunCostProjection` model projects costs and the orchestrator halts spending before the cap.

**Diagnosis:**
```bash
bernstein cost                     # shows spend breakdown
bernstein status                   # shows current spend vs budget
cat .sdd/runtime/cost_report.json
```

**Resolution:**
- Increase `budget_usd` in `bernstein.yaml`.
- Use cheaper models for low-complexity tasks: the router maps `Complexity.LOW` tasks to `haiku` automatically (see `PLAN.model_by_complexity` in `src/bernstein/core/defaults.py`).
- Enable `batch_eligible` for non-urgent tasks (approximately 50% cost reduction via batch APIs).
- Review per-agent cost with `bernstein cost --by model` and kill runaway agents.
- Mark non-urgent tasks `batch_eligible` so they run through the batch router instead of the interactive path.

---

## 6. Permission Denied on Agent Spawn

**Symptom:** `RuntimeError: Permission denied executing claude: [Errno 13]`

**Cause:** The CLI binary exists but is not executable, or the workdir/log directory is not writable.

**Diagnosis:**
```bash
ls -la $(which claude)
ls -la .sdd/runtime/
```

**Resolution:**
- Fix binary permissions: `chmod +x $(which claude)`.
- Fix directory permissions: `chmod -R u+w .sdd/`.
- If running as a different user (e.g., in CI), ensure the user has write access to the project directory.

---

## 7. Task Server Unreachable

**Symptom:** `httpx.ConnectError: Connection refused` or agents cannot claim tasks. The orchestrator reports `TaskStoreUnavailable`.

**Cause:** The task server (default `http://127.0.0.1:8052`) is not running, crashed, or is bound to a different port.

**Diagnosis:**
```bash
curl -s http://127.0.0.1:8052/status | python3 -m json.tool
lsof -i :8052   # check what is listening
```

**Resolution:**
- Start the server: `bernstein run` starts it automatically; for standalone use, check `src/bernstein/core/server/server_launch.py`.
- If the port is in use, set a different port in `bernstein.yaml` or via `BERNSTEIN_PORT`.
- Check firewall rules if running server and agents on different machines.
- If the server crashed, check `.sdd/runtime/server.log` for the stack trace.

---

## 8. Worktree Corruption

**Symptom:** `WorktreeError: failed to create worktree` or `fatal: 'path' is already registered as a worktree`.

**Cause:** A previous agent crashed without cleaning up its git worktree. Git worktrees have hard references in `.git/worktrees/` that survive process death.

**Diagnosis:**
```bash
git worktree list          # shows all worktrees
ls .git/worktrees/         # stale entries may exist here
ls .sdd/worktrees/         # bernstein worktrees live here
```

**Resolution:**
```bash
git worktree prune         # removes stale worktree entries
# If a directory still exists but git lost track:
git worktree remove <path> --force
```
The orchestrator's worktree cleanup does this automatically when it reaps an agent, but manual intervention is needed when the `.git/worktrees/` metadata is inconsistent.

---

## 9. Merge Conflicts After Agent Completion

**Symptom:** Agent task completes (`DONE`) but merge fails. Log shows `MergeResult` with conflicts. Task may transition to `FAILED` or remain `DONE` without reaching `CLOSED`.

**Cause:** Two agents edited the same files concurrently. The `file_ownership` system and `check_file_overlap()` try to prevent this, but path inference from task titles is heuristic.

**Diagnosis:**
```bash
# Check the agent's branch:
git log --oneline agent/<session-id>
git diff main...agent/<session-id>
```

**Resolution:**
- The orchestrator will retry merges after other agents finish.
- Manually resolve: `git checkout agent/<branch> && git rebase main` then `git checkout main && git merge agent/<branch>`.
- Prevent future conflicts by adding explicit `owned_files` to tasks in plan YAML files.
- Increase the `depends_on` declarations between tasks that touch the same code.

**Injected skill files (`.claude/skills/bernstein-*.md`) causing conflicts on
*every* worker merge:** See [issue #2187](https://github.com/sipyourdrink-ltd/bernstein/issues/2187).
Each worker's worktree gets its own rendered copy of the always-injected
skills (`bernstein-completion-protocol.md`, `bernstein-signal-check.md`, plus
role-specific skills), with session-specific content
(`{{SESSION_ID}}`/`{{TASK_IDS}}`). If an agent's `git add -A` stages these
files, every worker merge conflicts on them - not because of real work
overlap, but because two agents' injected boilerplate collides. As of this
fix, `inject_skills()` registers each injected path in the target repo's
`.git/info/exclude` (resolved correctly for worktrees via
`git rev-parse --git-path info/exclude`), so the skills stay readable by
Claude Code but are never staged or committed. If you still see this on an
older Bernstein version, manually run `git rm --cached .claude/skills/bernstein-*.md`
and add the paths to `.git/info/exclude` to unblock merges.

### 9a. A finished task is not merged and the run waits

**Symptom:** The task is `done`, but its work is not merged and no new agents start. The log says `Approval gate: task <id> pending review`.

**Cause:** The task changes a [protected file](security-and-identity.md#protected-files), such as a CI workflow or `.bernstein/rules.yaml`. Such work waits for you in every approval mode.

**Resolution:** Run `bernstein pending` to see the files and the commit. Read the change with `git diff HEAD...<commit>`, then run `bernstein approve <id>` or `bernstein reject <id>`. After an hour without an answer (or `timeout_hours` of an approval workflow) the run goes on without this work.

---

## 10. Config File Errors (bernstein.yaml)

**Symptom:** `ValidationError` on startup, or unexpected default values being used.

**Cause:** Missing required fields, invalid YAML syntax, or type mismatches in `bernstein.yaml`.

**Diagnosis:**
```bash
python3 -c "import yaml; yaml.safe_load(open('bernstein.yaml'))"
```

**Resolution:**
- Check YAML syntax (indentation, colons, quotes).
- Required top-level fields: `cli`, `roles`. Optional: `budget_usd`, `max_agents`, `model`, `effort`.
- Boolean values must be `true`/`false` (not `yes`/`no` in strict mode).
- Refer to `CONFIG.md` for the full schema.

### 10a. `Rules in .bernstein/rules.yaml cannot be enforced as written`

**Symptom:** `bernstein run` exits `3` with this message and starts no agents. If the file breaks while a run is in progress, finished tasks are not merged and the log names `rules.yaml` as the reason.

**Cause:** A mistake in `.bernstein/rules.yaml`: YAML that does not parse, an unknown `type` or `severity`, a missing field, or a regex that does not compile. Such a rule used to be skipped with a warning, or to report a violation without blocking, so the work it should have stopped was merged.

**Resolution:** Correct each line the message lists. The comment at the top of this repository's own [`.bernstein/rules.yaml`](https://github.com/sipyourdrink-ltd/bernstein/blob/main/.bernstein/rules.yaml) lists every field.

### 10b. `git could not produce the diff`

**Symptom:** A `forbidden_pattern` rule is violated with `git could not produce the whole diff`, the janitor rejects a task with `guardrail:readable_diff`, or `bernstein policy check` fails with a message from git.

**Cause:** Git failed, so the check has not seen the change. Examples are a git setting with an invalid value, a file above 1 GB, a repository that git refuses to open, and, for rules and policies, a directory that is no git repository.

**Resolution:** Find the reason, correct it and run the task again.

- Rule: the log has a warning `git diff ... failed in ...`, which ends with git's message.
- `bernstein policy check`: its output contains git's message.
- Janitor: the log has a warning `Failed to get git diff`, which names the git command but not the reason. Run that command in the repository to see git's message. If there is no such warning, run `git status` and `git log` there.

### 10c. A rule or guardrail matches in a file the task did not write

**Cause:** Checks read binary files as text, so a pattern can match in one. The janitor also charges a merge commit that names the task with everything it brings in that the run branch did not have, which can include changes of the main line or of other tasks.

**Resolution:** For a binary file, limit the rule with `files` or `exclude`. If the agent merged a main line that was ahead of the run branch, bring the run branch up to date before the next merge. That does not help if several tasks share a branch, or if the work is judged without a merge preview or lands by fast-forward.

---

## 11. MCP Server Connection Failures

**Symptom:** Agent spawns but cannot connect to MCP servers. Log shows MCP handshake timeouts or `"connection refused"` for MCP endpoints.

**Cause:** The MCP server definition in `~/.claude/mcp.json` or `bernstein.yaml` `mcp_servers` points to a server that is not running, has a bad URL, or requires env vars that are not set.

**Diagnosis:**
```bash
cat ~/.claude/mcp.json                    # global MCP config
grep mcp_servers bernstein.yaml           # project-level overrides
```

**Resolution:**
- Start the MCP server before running Bernstein.
- Check that `${VAR}` references in MCP server configs resolve to actual env vars (the adapter calls `_resolve_env_vars()` recursively).
- Not all adapters support runtime MCP injection. Claude, Cursor, and Kilo support `--mcp-config`/`--add-mcp`/`--mcp` flags; others (Kiro, OpenCode, Continue, Tabby, Cody) ignore the `mcp_config` parameter.

**Symptom:** A server you use in an interactive Claude Code session is missing from a spawned `claude` agent, with no error.

**Cause:** Spawned `claude` agents run with `--strict-mcp-config`, so they get only the servers bernstein passes. Servers Claude Code discovers on its own (`claude mcp add` at user or local scope, a repo's `.mcp.json`, plugins, connectors) are not added.

**Resolution:** Declare the server in `bernstein.yaml` `mcp_servers`, or in `~/.claude/mcp.json`. Both are read by bernstein and passed to every spawned `claude` agent.

**Symptom:** A spawned `pi` agent no longer has a tool that a pi extension gives you interactively, such as an MCP server added through an extension.

**Cause:** Spawned `pi` agents run with `--no-extensions`. Pi has no MCP of its own; MCP servers and other tools reach it as extensions, which it discovers in `~/.pi/agent/extensions/` and in the repository's `.pi/extensions/`. Without the flag every spawned agent loaded the operator's personal extensions (#5965).

**Resolution:** None needed for a run bernstein governs: bernstein passes pi no extension of its own. Use an adapter that takes `mcp_config` (for example `claude`) when a task needs an MCP server.

---

## 12. Agent Timeout (Watchdog Kill)

**Symptom:** A working `pi` agent is killed for a stale heartbeat while its runner log stays empty before its first artifact (#6943).

**Cause:** Interactive Pi writes its TUI instead of streaming events to the redirected runner log, leaving log-mtime liveness without an activity signal. Even in JSON mode, Pi waits for EOF when stdin is a pipe; inheriting an open pipe can keep the log empty.

**Resolution:** The Pi adapter launches `pi --no-extensions --print --mode json` with stdin connected to the null device, so Pi receives EOF immediately and non-interactive JSON events reach the runner log as the agent works. Update Bernstein if the spawned command lacks these flags or still inherits stdin. This uses the existing log-mtime liveness signal; it does not disable heartbeat escalation or increase its thresholds. JSON mode alone exits 0 after a failed turn, so the adapter runs pi under `python -m bernstein.adapters.pi_json_launcher`, which passes every event through and exits 1 when the last assistant message stopped on `error`, `aborted` or `length` (127 when `pi` is missing, 126 when it cannot be executed, `128 + N` when a signal kills it).

**Symptom:** Agent is killed mid-task. Log shows `"Timeout after Xds: pid=... - sending SIGTERM"`.

**Cause:** The agent exceeded its wall-clock timeout. Default is 1800s (30 min). Scope-based timeouts: small=15min, medium=30min, large=60min. XL roles (architect, security, manager) get 120min. Adaptive timeouts (`core/orchestration/adaptive_timeout.py`) can adjust these based on historical task durations. All timeout constants are in `src/bernstein/core/defaults.py` (`TASK.scope_timeout_s`, `TASK.xl_timeout_s`).

**Diagnosis:**
```bash
grep -i "timeout" .sdd/runtime/<session>.log
```
Once the agent's worktree has been removed, its log is in `.sdd/runtime/agent_logs/<session>/`.

**Resolution:**
- Increase `timeout_seconds` per-agent or in the orchestrator config.
- Break large tasks into smaller scopes (small/medium).
- The watchdog sends SIGTERM first, waits 30s for graceful shutdown, then SIGKILL.
- A timed-out, crashed or recycled agent's work is merged only when its task was already accepted (`done`). Otherwise nothing reaches the run branch: uncommitted edits are kept on `salvage/<session>`, unmerged commits under `refs/graveyard/<session>-<ts>`, and the task's progress log names the ref and sha. Inspect with `git log -p salvage/<session>`; reuse with `git cherry-pick` or `git checkout salvage/<session> -- <path>`.
- If agents consistently time out, the task scope or complexity rating may be wrong.

---

## 13. Orphaned Tasks (Agent Crash Mid-Task)

**Symptom:** Task is stuck in `CLAIMED` or `IN_PROGRESS` with no live agent. Eventually transitions to `ORPHANED`.

**Cause:** The agent process died (OOM, SIGKILL, machine reboot) without reporting completion. The heartbeat monitor detects this and marks the task `ORPHANED`.

**Diagnosis:**
```bash
bernstein status                          # shows orphaned tasks
curl -s http://127.0.0.1:8052/tasks?status=orphaned
```

**Resolution:**
- The orchestrator auto-recovers orphaned tasks: `ORPHANED -> OPEN` (requeue) or `ORPHANED -> DONE` (if partial work is mergeable).
- If auto-recovery fails, manually requeue: `curl -X POST http://127.0.0.1:8052/tasks/<id>/reopen`.
- Check if the agent was OOM-killed (exit code 137): reduce concurrent agents or increase system memory.

---

## 14. Dependency Deadlock (Blocked Tasks)

**Symptom:** Tasks remain in `BLOCKED` state indefinitely. No agents are spawned for them.

**Cause:** Circular or unresolvable `depends_on` references between tasks. Task A depends on B, B depends on A (or a longer cycle).

**Diagnosis:**
```bash
curl -s http://127.0.0.1:8052/tasks?status=blocked | python3 -m json.tool
# Check depends_on fields for cycles
```

**Resolution:**
- Remove circular dependencies in your plan YAML.
- The task store validates dependencies on creation and raises HTTP 422 for cyclic deps, but runtime dependency changes can still deadlock.
- Manually unblock: transition the blocking task to `CANCELLED` or `DONE`.

---

## 15. Spawn Failure (Fast Exit Detection)

**Symptom:** `SpawnError: agent exited within 2s` immediately after spawn.

**Cause:** The adapter's `_probe_fast_exit()` detects that the process died before it could start working. Common causes: missing API key, invalid model name, CLI crash on startup.

**Diagnosis:**
```bash
cat .sdd/runtime/<session>.log   # usually contains the CLI's error message
```

**Resolution:**
- Read the log file. The CLI's stderr is captured there.
- Common fixes: set API key, fix model name (check `_MODEL_MAP` in the adapter), install missing dependencies.
- If the CLI requires interactive setup (e.g., `opencode auth login`), run it manually first.

**Related - `Spawn deferred ... is in cooldown after recent failure`:** after an agent of an adapter dies with an adapter-level failure (for example the provider kept answering 429), the adapter backs off for `spawn_failure_cooldown_s` (5 min); the adapter health monitor can trip the same way. This is not a task failure: the orchestrator hands the claimed tasks back to the open pool (`POST /tasks/{id}/release`) without spending their retry budget, and claims them again once the backoff ends. If tasks keep cycling through deferrals, the cause is upstream capacity (provider quotas or rate limits), not the tasks.

---

## 16. Stale PID Files

**Symptom:** `bernstein ps` shows agents that are not actually running. New agents fail to spawn because Bernstein thinks slots are full.

**Cause:** PID metadata files in `.sdd/runtime/pids/` were not cleaned up after agent exit. This happens when the orchestrator is killed with SIGKILL (no cleanup hook).

**Diagnosis:**
```bash
ls .sdd/runtime/pids/
# For each PID file, check if process is alive:
cat .sdd/runtime/pids/<file>.json | python3 -c "import sys,json; print(json.load(sys.stdin)['pid'])"
```

**Resolution:**
```bash
rm .sdd/runtime/pids/*.json   # safe to delete; they are recreated on spawn
```
The `bernstein stop` command cleans these up, but hard kills (SIGKILL, power loss) leave them behind.

---

## 17. JSONL State File Corruption

Older task journals can lack `created_at` even when every row is intact.
Replay reports `0.0` for an unknown creation time. If a task with that
marker finishes, its numeric archive duration is also `0.0` and should be
excluded from elapsed-time calculations. A later valid timestamp can fill
the gap. Missing fields retain the last known value. An explicit `null`
clears a nullable timestamp, including completion when a task reopens.
Keep the original journal. Do not substitute restart time for missing history.

**Symptom:** Task server fails to start with a JSON parse error. A JSONL state file (for example `.sdd/metrics/tasks.jsonl`) contains incomplete lines, or the shared JSON backlog `.sdd/runtime/task-backlog.json` fails to parse.

**Cause:** JSONL state files are persisted via append writes. If the process is killed mid-write, the last line may be truncated.

**Diagnosis:**
```bash
python3 -c "
import json
for i, line in enumerate(open('.sdd/metrics/tasks.jsonl'), 1):
    try: json.loads(line)
    except: print(f'Bad line {i}: {line[:80]!r}')
"
```

**Resolution:**
- Delete the corrupted last line(s). The JSONL format is append-only, so all prior lines are valid.
- For `.sdd/runtime/access.jsonl` (the request log), truncation is safe since it is append-only and non-authoritative.
- Consider switching to the PostgreSQL backend (`src/bernstein/core/persistence/store_postgres.py`) for production deployments.

---

## 18. Template Rendering Failure

**Symptom:** `TemplateError` when spawning an agent. The role prompt cannot be rendered.

**Cause:** The `templates/roles/<role>.md` file (or directory) is missing, contains invalid Jinja2 syntax, or references undefined variables.

**Diagnosis:**
```bash
ls templates/roles/           # check role file/directory exists
python3 -c "from bernstein.templates.renderer import render_role_prompt; print(render_role_prompt('backend', {}))"
```

**Resolution:**
- Ensure the role name in the task matches a directory in `templates/roles/`. Each role directory contains `system_prompt.md`, `task_prompt.md`, and `config.yaml`.
- Check Jinja2 syntax in the template (unclosed `{% %}` blocks, undefined `{{ var }}`).
- Custom roles need a corresponding template directory with the required files.

---

## 19. Container Isolation Failures

**Symptom:** `ContainerError` when spawning with `isolation: container`.

**Cause:** Docker/Podman is not running, the agent image does not exist, or resource limits are too restrictive.

**Diagnosis:**
```bash
docker ps                         # is Docker running?
docker images | grep bernstein    # does the agent image exist?
```

**Resolution:**
- Start Docker: `docker info` should succeed.
- Build the image: set `auto_build_image: true` in `ContainerIsolationConfig` or build manually.
- Increase `memory_mb` and `cpu_cores` if agents are being OOM-killed inside containers.
- For two-phase sandbox (Codex-style), Phase 1 needs network for deps, Phase 2 runs network-disabled.

---

## 20. Plan YAML Parse Errors

**Symptom:** `bernstein run plans/my-project.yaml` fails with a parse error or silently produces no tasks.

**Cause:** The plan YAML structure does not match the expected schema. Stages need `steps`, steps need `goal` and `role`.

**Diagnosis:**
```bash
python3 -c "
import yaml
plan = yaml.safe_load(open('plans/my-project.yaml'))
print(yaml.dump(plan, default_flow_style=False))
"
```

**Resolution:**
- Required plan structure:
  ```yaml
  stages:
    - name: stage_name
      steps:
        - goal: "What to do"
          role: backend
          priority: 2
          scope: medium
          complexity: medium
  ```
- Stage-level `depends_on: [other_stage]` must reference existing stage names.
- Step fields: `goal` (required), `role` (required), `priority`, `scope`, `complexity` (optional with defaults).
- Validate with `python3 -c "from bernstein.core.planning.plan_loader import load_plan; load_plan('plans/my-project.yaml')"`.

---

## 21. Janitor `path_exists` Fails on a Correctly-Placed File (Acceptance-Path Mismatch)

**Symptom:** A task's actual code/test changes are correct and merge cleanly, but the janitor still fails it with `path_exists: <some/guessed/path>`, the task retries and fails again with the identical mismatch, and enough of these in a run trip the `>75% of tasks failing` sev1 orchestration pause. See issue [#2186](https://github.com/sipyourdrink-ltd/bernstein/issues/2186).

**Cause:** The manager's decomposition writes `completion_signals` with exact literal file paths guessed at planning time (e.g. `path_exists: packages/db/test/seed-workers.test.ts`), before any code exists. Workers legitimately place new files at the repo's actual idiomatic location (e.g. `packages/db/src/__tests__/seed-workers-demo-link.test.ts`). The literal path never existed and never will; the check is a coin flip decided before implementation starts, and retries can't fix a decomposition-time guess.

**Diagnosis:**
```bash
grep "janitor failed" .sdd/runtime/*.log
# Look for `path_exists: <path>` entries where the referenced directory
# convention (e.g. `test/` vs `src/__tests__/`) doesn't match what's
# actually in the repo:
find . -name "*<basename-without-extension>*"
```

**Resolution:**
- **Default behavior is unchanged**: `path_exists` with a plain literal
  path still means exactly that path - operators can rely on the check
  meaning the path they wrote.
- **Explicit glob syntax always works**: a criterion that itself contains
  glob characters (e.g. `path_exists: packages/db/**/seed-workers*.test.ts`)
  is evaluated as a glob pattern. This is opt-in per-check by
  construction, and the recommended way for plans/decompositions to
  express "a test file matching this shape exists" without guessing the
  repo's directory convention.
- **Opt-in fuzzy fallback**: set `BERNSTEIN_JANITOR_FUZZY_PATHS=1` to make
  a literal miss fall back to a fuzzy pattern derived from the basename
  (`**/<stem>*<suffix>`), tolerating a different directory
  depth/convention. Default OFF. When a fuzzy match satisfies a check, the
  janitor logs a WARNING (`janitor path_exists: FUZZY MATCH ...`) naming
  the literal path that missed, the pattern tried, and the path that
  matched - check `.sdd/runtime/*.log`. See
  [CONFIG.md](CONFIG.md#3-environment-variables).
- **Known limitation:** `test_passes` signals (e.g. `pnpm exec vitest run
  test/seed-workers.test.ts`) still reference the manager's guessed literal
  path and are not rewritten by this fix - a command-level mismatch there
  will still fail. If you hit this, prefer directory-wide test commands
  (`pnpm --filter db test`) in the plan/decomposition rather than a single
  guessed file path.
- If the manager's decompositions repeatedly guess paths for a repo with an
  unusual layout, consider using `glob_exists` (already supported) instead
  of `path_exists` in hand-authored plan YAML.

---

## 22. Task Fails Verification with "pointed inside an ephemeral agent worktree" or a Gitignore Cause

**Symptom:** A task the agent reported as complete fails janitor verification
with a `path_exists` detail like `signal path '...' pointed inside an
ephemeral agent worktree; repo-relative path '...' does not exist in the
operator checkout`, possibly followed by `matches gitignore rule [...]`. See
issue [#2760](https://github.com/sipyourdrink-ltd/bernstein/issues/2760).

**Cause:** Filesystem completion signals (`path_exists`, `glob_exists`,
`file_contains`) are verified against the operator checkout, not the agent's
worktree. Agent worktrees (`.sdd/worktrees/<session>/`,
`.sdd/runtime/worktrees/<session>/`) are deleted after the run, so a file
that exists only there was never delivered. Signals whose path points inside
a worktree are translated to their repo-relative form and checked against
the merged result. The most common delivery failure is a `.gitignore` rule
matching the deliverable: the git-based merge-back stages only tracked-able
files, so an ignored artifact silently never leaves the worktree. Previously
this reported done/HEALTHY with zero deliverable in the checkout; now it
fails verification with the cause named.

**Resolution:**
- If the detail names a gitignore rule, either write the deliverable to a
  non-ignored path or amend the ignore rule, then rerun.
- If no gitignore rule is named, the artifact was not merged back at all -
  check `merge_preflight` lines in `.sdd/runtime/*.log` for a refused or
  conflicted merge (see also issue #2756).
- Verify delivery manually: the path in the detail message is repo-relative;
  check it exists in your checkout after the run.

---

## 23. QA Tasks Fail with "Failed to spawn: ruff" in a Non-Python Repository

**Symptom:** Every QA-role task in a repository that is not Python (for
example TypeScript on Bun) fails, is retried, and fails identically. The agent
log shows `error: Failed to spawn: ruff` or `command not found`. See issue
[#6138](https://github.com/sipyourdrink-ltd/bernstein/issues/6138).

**Cause:** The built-in QA role prompt (`templates/roles/qa/`) used to tell
every QA agent to run `uv run ruff check src/` unconditionally. In a
repository without Python or `ruff` the agent followed that instruction, the
spawn failed, and nothing about the code under test was wrong. The QA prompt
now tells the agent to find and use the repository's own lint, format and test
commands, and names `ruff` and `scripts/run_tests.py` only when the repository
uses them.

**Diagnosis:**
```bash
grep -n "ruff\|uv run" .sdd/runtime/<session>.log   # which command was run
```

**Resolution:**
- Upgrade to a release that includes the neutral QA prompt.
- The other built-in role prompts (`backend`, `frontend`, `devops`, ...) still
  name the Python toolchain. If an agent in one of those roles fails the same
  way, add a `critical` entry to `.sdd/recommendations.yaml` that names the
  repository's real toolchain; it reaches every role:
  ```yaml
  recommendations:
    - id: toolchain
      category: verification
      severity: critical
      text: 'This repository is TypeScript on Bun. Never run ruff, uv or pytest; use bun.'
      applies_to: []   # empty = every role
  ```
  The top-level `recommendations:` key is required; a bare list is ignored.

---

## 24. Task Fails with "finished without changing anything"

**Symptom:** A task is retried, and in the end fails, with the reason `Agent
<session> finished without changing anything: git sees no commits and no edited
or new files in its worktree`. `bernstein status` shows the reason. See issue
[#8472](https://github.com/sipyourdrink-ltd/bernstein/issues/8472).

**Cause:** The task has no completion signals, so only its agent said that it
was done, and git found no change in the agent's worktree. Files that a
`.gitignore` rule matches do not count: they are never merged back.

An agent with several tasks has one branch, so the work of one task can be
merged together with another. The retry then has nothing left to change and can
end as failed. The reason then adds `Merge <commit> of agent <session>, which
also had task <id>, may already contain this work`. Check that commit before you
run the task again. The merge is not named after the orchestrator has restarted
or dropped that agent's session.

A task may end without a change when:

- its role plans or judges: `manager`, `vp`, `visionary`, `analyst`, `reviewer`
  or `adversary`;
- its role is `architect`, `qa` or `security`, it names no files, and its type
  is not `fix`;
- its type is `research` or `upgrade_proposal`;
- it has completion signals or delivers an artifact, which are checked instead;
- it was split into subtasks, or is a chunk of a swarm migration.

**Resolution:**
- Read `.sdd/runtime/<session>.log`. The agent may have found the work already
  done, or may have described the change without making it.
- If the result is something other than a change in the repository, declare it
  in the plan with `completion_signals` or an [`artifact_spec`](artifacts.md).

---

## Quick Reference: Exit Codes

| Exit code | Meaning | Likely cause |
|-----------|---------|--------------|
| 0 | Success | Normal completion |
| 1 | General error | CLI error, bad config |
| 124 | Timeout | Watchdog killed the agent |
| 126 | Permission denied | Binary not executable |
| 137 | SIGKILL (OOM) | Kernel OOM killer or manual kill -9 |
| -2 | SIGINT | User Ctrl+C |
| -9 | SIGKILL | Force kill |
| -15 | SIGTERM | Graceful shutdown |

## Quick Reference: Log Locations

| File | Purpose |
|------|---------|
| `.sdd/runtime/<session>.log` | Per-agent stdout/stderr |
| `.sdd/runtime/pids/<session>.json` | PID metadata for `bernstein ps` |
| `.sdd/backlog/{open,claimed,closed}/` | YAML task specs (persistent backlog tree) |
| `.sdd/runtime/task-backlog.json` | Shared JSON backlog for external workers (`bernstein backlog claim`) |
| `.sdd/runtime/cost_report.json` | Run cost tracking |
| `.sdd/runtime/access.jsonl` | HTTP request log (rotated at 10 MiB, 1 backup retained) |
| `.sdd/runtime/server.log` | Task server logs |
| `.sdd/runtime/heartbeats/<session>.json` | Live agent progress (updated every 15s) |

## Quick Reference: Diagnostic Commands

```bash
# Check overall system state
bernstein status
bernstein doctor

# Generate a full debug bundle (collects logs, config, metrics, git state)
bernstein debug

# List all tasks by status
curl -s http://127.0.0.1:8052/tasks?status=open | python3 -m json.tool
curl -s http://127.0.0.1:8052/tasks?status=claimed | python3 -m json.tool
curl -s http://127.0.0.1:8052/tasks?status=orphaned | python3 -m json.tool

# Inspect a specific agent session
bernstein ps                                 # list running agents and their PIDs
cat .sdd/runtime/<session>.log               # tail agent output
cat .sdd/runtime/pids/<session>.json         # PID + metadata

# Check cost
bernstein cost                               # spend breakdown
bernstein cost --by model                    # breakdown by model
bernstein cost --last 24h                    # last 24 hours only
cat .sdd/runtime/cost_report.json | python3 -m json.tool

# Run tests via the sharded runner
uv run python scripts/run_tests.py -x

# Prune stale worktrees (safe to run any time)
git worktree prune

# Validate config
python3 -c "import yaml; yaml.safe_load(open('bernstein.yaml'))"
bernstein doctor
```

## Getting Help

If you cannot resolve an issue with this guide:

1. **Run `bernstein doctor`** - the built-in diagnostic prints the most common configuration problems.
2. **Run `bernstein debug`** - generates a debug bundle with logs, config, metrics, and git state for sharing.
3. **Check agent logs** - `.sdd/runtime/<session>.log` contains the full CLI output including provider error messages.
4. **Search GitHub Issues** - many error messages are already tracked at `https://github.com/sipyourdrink-ltd/bernstein/issues`.
5. **File a bug report** - include the output of `bernstein debug`, the relevant log snippet, and your `bernstein.yaml` (redact API keys).
