# Permission modes

Bernstein has four permission modes. The mode is picked once at startup and
stays fixed for the lifetime of the run.

**The tool-call hook that applies `permission_rules:` does not use the mode or
a rule's `severity`.** `deny` and `ask` hold as written in every mode. The
relaxation described below is what `PermissionRuleEngine` computes when a
caller passes it a mode; the hook passes none. See
[Where the rules are applied](#where-the-rules-are-applied).

This page is the operator's guide to choosing the right mode. If you
just want a one-line answer:

- **Local hacking, you trust the agent**: `bypass`
- **Read-only review of an agent's plan**: `plan`
- **Headless / CI / scheduled runs**: `auto`
- **Interactive run on a fresh repo**: `default` (this is the default)

---

## The four modes at a glance

The modes form a strict ordering from most permissive to most
restrictive. Critical rules are **never** relaxed in any mode. The tables in
this section and the next describe the rule engine, not the tool-call hook.

| Mode      | Rank | One-liner                                                          |
|-----------|:---:|---------------------------------------------------------------------|
| `bypass`  | 0   | Skip all approvals. Only critical-severity rules still apply.       |
| `plan`    | 1   | Enforce critical+high rules. Useful for dry-runs and plan reviews.  |
| `auto`    | 2   | Enforce critical+high+medium rules. Suited to non-interactive runs.  |
| `default` | 3   | Enforce every rule, ask on anything ambiguous. The interactive default. |

### `bypass` - most permissive

Only critical-severity rules are enforced. High/medium/low rules are
relaxed to `allow`. The approval gate is **skipped** at task completion
(`bypass_enabled=True`), except for a change to
[protected files](../operations/security-and-identity.md#protected-files).
This is the mode behind the legacy `dangerously-skip-permissions` value.

Use when: you're running on your own dev box, you trust the agent and
the goal, and you want to see what it does without prompts. Do **not**
use in CI, on shared machines, or against repos that contain secrets
your agent shouldn't touch.

### `plan` - review-friendly

Enforces critical and high rules, relaxes medium and low. Most
destructive things are still gated, but quality-of-life prompts get out
of the way.

Use when: you want to see an agent's plan and a small amount of
exploratory tool use without the full approval ceremony. The legacy
`plan` and `plan_mode` values both map to this mode.

### `auto` - the headless choice

Enforces critical, high, and medium rules; only low-severity rules are
relaxed. No legacy flag; select it explicitly when no operator is at the
keyboard.

Use when: a scheduled job, CI runner, or automation harness drives the
orchestrator. The mode protects against the most common destructive
mistakes while keeping prompts to a minimum.

### `default` - the interactive default

Every rule is enforced as written. Tool calls that match no rule fall
through to `ask`, escalating to a human prompt. Approval gates run as
designed.

Use when: an operator is at the keyboard, the agent is new to the repo,
or the goal involves anything reversible. This is the safest setting
and what new users should start on.

---

## When to use which - decision matrix

| Situation                                              | Recommended mode |
|--------------------------------------------------------|------------------|
| First time running an agent in a repo                  | `default`        |
| You want to inspect the plan before any tool runs      | `plan`           |
| Headless run from CI / cron / scheduler                | `auto`           |
| Local dev box; you trust the agent and the goal        | `bypass`         |
| Repo holds secrets the agent should not touch          | `default`        |
| You hit "ask" prompts every few seconds and it's fine  | `default`        |
| You hit "ask" prompts every few seconds and it's not   | step down to `auto` |
| You disabled all rules and still see prompts           | check hooks (next section) |

Rule of thumb: pick the strictest mode that lets the agent finish
without you intervening every minute. Climbing past `auto` should be a
deliberate choice, not a reaction to friction.

---

## How a tool call gets resolved

The rule engine and resolution matrix resolve a call in four steps, with the
mode taking part in step 2. The tool-call hook does not: it takes the first
matching rule's action as written, and a call that no rule matches passes it.
No run path calls `PermissionResolutionMatrix`, so steps 3 and 4 and the hook
resolution rules below describe library code.

1. **Match a rule.** `PermissionRuleEngine` walks the rule list in
   declaration order. First match wins. No match falls through to
   `default_for_no_match(mode)` (`default` → `ask`; everything else →
   `allow`).
2. **Apply mode relaxation.** The matched rule has an action
   (`allow`/`ask`/`deny`) and a severity. The compatibility matrix
   below converts it into an *effective action*.
3. **Resolve hooks.** `PermissionResolutionMatrix` combines the
   effective action with whatever any hooks returned (`allow` /
   `deny` / `neutral`). Hooks can restrict an `allow`, but they
   cannot override a `deny` or bypass an `ask`.
4. **Apply outcome.** `ALLOW` → tool executes. `ASK` → human prompt
   (interactive only). `DENY` → tool blocked.

### Mode × severity → enforced?

| Mode      | critical | high     | medium   | low      |
|-----------|----------|----------|----------|----------|
| `bypass`  | enforced | relaxed  | relaxed  | relaxed  |
| `plan`    | enforced | enforced | relaxed  | relaxed  |
| `auto`    | enforced | enforced | enforced | relaxed  |
| `default` | enforced | enforced | enforced | enforced |

`Relaxed` means the rule's action is overridden to `allow`. **Critical
rules are never relaxed**, regardless of mode.

### Hook resolution rules

Once you have an effective action and a hook outcome:

1. Effective rule = `DENY` → **DENY** (hooks cannot override)
2. Effective rule = `ASK` → **ASK** (hooks cannot bypass humans)
3. Effective rule = `ALLOW` + hook = `DENY` → **DENY**
4. Effective rule = `ALLOW` + hook = `ALLOW`/`NEUTRAL` → **ALLOW**
5. No rule + hook = `DENY` → **DENY**
6. No rule + hook = `ALLOW` → **ALLOW**
7. No rule + hook = `NEUTRAL` → **ASK** (default to safety)

If a `permission_rules` entry refused a call you expected to pass, or let one
through, read [Where the rules are applied](#where-the-rules-are-applied)
instead: the hook does not use the resolution chain above.

---

## Configuration

### `OrchestratorConfig.permission_mode`

The mode is a string field on `OrchestratorConfig`
(`src/bernstein/core/tasks/models.py`); the orchestrator passes it through
`resolve_mode()` at startup. There is currently no dedicated
`bernstein run` flag or `bernstein.yaml` key for it.

```python
OrchestratorConfig(permission_mode="auto")  # bypass | plan | auto | default
```

If unset (`None`), the orchestrator falls back to `default`; an
unrecognised value also falls back to `default` and logs a warning.

### Legacy value mapping

`resolve_mode()` still accepts these older names (`LEGACY_FLAG_TO_MODE`) and quietly maps them:

| Legacy value                         | Canonical mode |
|--------------------------------------|----------------|
| `dangerously-skip-permissions`       | `bypass`       |
| `dangerously_skip_permissions: true` | `bypass`       |
| `plan` / `plan_mode`                 | `plan`         |
| `auto`                               | `auto`         |
| `default` / unset                    | `default`      |

`resolve_mode()` checks canonical names first, then legacy names, then
falls back to `default` with a warning.

---

## Where the rules are applied

A `deny` or `ask` rule is applied by a `PreToolUse` hook that the `claude`
adapter passes to the agent on its command line, together with the rules as
they were when the agent started.

- `deny` refuses the call. Permission modes do not relax it, or `ask`.
- `ask` goes to the approval queue, and is refused when `approvals.interactive`
  is off. `approvals.smart_auto_approve` does not answer it. An always-allow
  entry that an operator saved does, because a person decided it.
- A decision made from another process, such as `bernstein approve-tool`, is
  not yet seen by the waiting hook, so a queued `ask` is refused when its time
  runs out. Today only a saved always-allow entry lets such a call through.
- A `command` rule for `Bash` marked `deny` or `ask` also covers `Monitor` and
  `PowerShell`.
- A `deny` or `ask` command pattern is tried on the whole line and on each
  command chained with `&&`, `||`, `;`, `|`, `&` or a newline. A backslash at
  the end of a line joins it to the next, except for an `allow` when the tool is
  `PowerShell` or the command contains `#`. An `allow` applies only when every
  part matches it.

What refuses, and when:

- At run start: a rules file that cannot be read, a faulty rule or a section
  name close to `permission_rules`, such as `permission_rule` (other unknown
  names are ignored); and a `deny` or `ask` rule when the configured
  adapter is neither `claude` nor `auto`.
- At each spawn, failing that task after the run has started: a `deny` or `ask`
  rule when routing or failover picks another adapter, or with a container, a
  sandbox or a runtime bridge, none of which can refuse a single tool call.
  `bernstein worker` spawns this way too.
- ACP sessions, `bernstein compare` and other callers that start an adapter
  themselves apply the rules with the `claude` adapter and do not refuse for
  other adapters. They look for the rules in the directory they start in, or in
  the project that owns a `.sdd/worktrees` or `.sdd/workspaces` directory.

## Limits of the rules

This is a guard against an agent's mistakes, not a sandbox.

- `command` rules match the command text, so another spelling of the same
  command passes. A tool name that no tool has never matches.
- The line is split on separators only. Command substitution, backticks,
  `bash -c`, aliases, variables, subshell brackets, shell keywords such as
  `then`, and words placed before the command are not looked into. An `allow`
  ending in `*` also covers substitutions and redirections that follow.
- For `allow`, quotes are not parsed: a separator inside quotes or a heredoc
  also cuts the line, so an `allow` such as `grep *` or `git commit *` does not
  cover it and a following `deny` refuses it. An `allow` pattern that contains
  a separator never matches. `deny` and `ask` can match quoted text.
- An unpaired quote, such as an apostrophe in a comment, turns off the reading
  that respects quotes. A `deny` or `ask` pattern can then miss a flag that
  follows a quoted separator.
- `path` rules see the path a file tool names. A shell command can open the
  file, a search of a parent directory (`Grep`, `Glob`) can show its content or
  name, and an MCP tool that names its argument differently is not matched.
- Claude Code managed settings outrank the command line. With
  `allowManagedHooksOnly` or a managed `disableAllHooks`, the hook may not run,
  and Bernstein does not detect that.
- On Windows the hook needs Git Bash. Without it, Claude Code runs command hooks
  in PowerShell, and the hook command is POSIX shell. Claude Code documents that
  a hook that fails there can block the call, so allowed calls may be refused
  too; a version without that behaviour may let a denied call through. Neither
  case has been tested.
- The hook keeps the `PYTHONPATH` the run started with. Other environment
  variables that redirect Python are not covered.
- `deny` and `ask` path rules also apply relative to a checkout under
  `.claude/worktrees/`, `.sdd/worktrees/` or `.sdd/workspaces/`. `allow` rules
  and the `owned_files` policy do not, because an agent can create such a
  directory itself. An in-scope edit inside a nested checkout is therefore
  refused. This includes the subagents of a `mode: batch` step.
- A rule path that is itself a symlink is not followed.
- An agent with a shell can change the operator's files, including the rules
  for later spawns and the approval records.

## Worked example

You run an agent in `auto` mode. Your `.bernstein/rules.yaml` says
(rules live in a flat list under the `permission_rules:` key; `id` and
`action` are required, and a rule without them refuses the start):

```yaml
# .bernstein/rules.yaml
permission_rules:
  - id: deny-rm-root
    action: deny
    severity: critical
    tool: Bash
    command: "rm -rf /*"
  - id: ask-rm-recursive
    action: ask
    severity: high
    tool: Bash
    command: "rm -rf *"
  - id: ask-write
    action: ask
    severity: low
    tool: Write
```

See [security-hardening.md](../security/security-hardening.md) for the
full field reference (`id`, `action`, `severity`, `tool`, `command`,
`path`, `description`).

The agent calls:

- `Bash("rm -rf /")` matches rule 1: **DENY**.
- `Bash("rm -rf *")` matches rule 2: **ASK**.
- `Write("README.md", ...)` matches rule 3: **ASK**, although its severity is
  low.

The results are the same in `default`, `plan`, `auto` and `bypass`. With
`approvals.interactive` off, both `ask` rules refuse the call, so this file
stops every `Write`.

---

## Code pointers

| File                                                    | What it does |
|---------------------------------------------------------|--------------|
| `src/bernstein/core/security/permission_mode.py`        | Canonical `PermissionMode` enum, `resolve_mode()`, compatibility matrix |
| `src/bernstein/core/security/permission_rules.py`       | `PermissionRuleEngine` - matches rules, applies mode relaxation |
| `src/bernstein/core/security/permission_matrix.py`      | `PermissionResolutionMatrix` - combines rule outcome with hook outcome (not connected) |
| `src/bernstein/core/security/approval.py`               | Approval gate - honours `bypass_enabled` when mode is `bypass` |
| `tests/unit/test_permission_mode.py`                    | 62 tests (37 test functions, several parametrized) covering every cell of the matrix |

---

## Related

- [Sandbox backends](sandbox.md) - what an agent can reach even when
  permissions allow a call.
- [`operations/runbooks.md`](../operations/runbooks.md) - automated
  remediation for the kinds of failures permissions are meant to
  prevent in the first place.
