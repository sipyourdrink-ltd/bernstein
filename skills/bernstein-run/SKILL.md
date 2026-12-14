---
name: bernstein-run
description: >
  Read Bernstein run status and receipts, then carry out an already
  approved bounded workflow when requested. Use for code changes,
  evidence-backed reports and operations snapshots, and to inspect
  progress, costs and the evidence behind a claimed result.
---

# Run a verified multi-agent goal

Bernstein is an open-source governance layer for AI agents, with a
deterministic scheduler. Discover the actual interface, inspect existing
evidence, and separate a request to read from permission to start work.

## Start with a read

1. List the tools exposed in this session. Reuse the installed Bernstein
   package or connector; do not build a second bridge or add a shell tool.
2. With the local MCP bridge, call `bernstein_status` and, when the user
   supplies an existing run ID, `bernstein_run_status`. An error accompanying
   `live: true` is a responding bridge, not a ready coordinator. A run ID or
   submission response does not establish completion.
3. With the separate hosted read-only service, use discovered `server_info`
   and `verify_receipt` or `explain_receipt` tools. Use only a receipt the
   user has approved for that service; prefer the public example for setup.
   The hosted verifier does not submit local jobs.
4. Return the observed version, run or receipt identifier, result and
   limitations. Distinguish integrity, a trusted signer and completeness.
   Verification with an embedded key alone does not establish the producer's
   identity; missing HMAC material remains unverifiable.

If a required tool is absent, report the missing client capability or
installation step. Do not change accounts, grants, models or spending to
make the check pass. A tool tier such as `core` limits catalogue size;
it is not a read-only policy and includes `bernstein_run`.

## Before a delegated workflow

Proceed only when the existing approval covers the exact workspace,
inputs, output, tool scope and budget. Reuse that approval without asking
again; if it does not cover the action, stop that action and continue
independent reads. Use the configured approval mechanism and keep its
record. `bernstein_approve` signs off an eligible result; it is not blanket
permission to start arbitrary work.

Keep the first task bounded: a report from an approved fixture, an
operations summary from a supplied snapshot, or a small change on a
working branch. Inspect the artifact and its acceptance checks before
reporting success. An administrative run container without executed tasks
does not prove delegated execution. Do not add production actions, general
shell access, automatic publishing or automatic deployment to the example.

## Local CLI prerequisites

Use this path only when the session already permits local CLI execution.
Hosted assistants with MCP tools do not need a shell fallback.

- `bernstein` on PATH (`pip install bernstein` or `uv tool install bernstein`).
- Run commands from the project root (the directory holding `.sdd/` after
  the first run).
- First-time setup: `bernstein init` scaffolds config and templates.

## Approved local CLI workflow

### 1. Submit

```bash
bernstein run -g "<goal>"
```

- The goal describes the approved deliverable and its acceptance criteria.
- Bernstein plans tasks, assigns roles (backend, frontend, qa, security,
  devops), and spawns agents in isolated git worktrees.
- Check the configured plan, provider and budget before submitting.

### 2. Monitor

```bash
bernstein status
bernstein cost
```

- `status` shows task summary and agent health.
- `cost` shows the spend so far against configured budgets.

### 3. Verify

```bash
bernstein lineage verify <run_id>
bernstein audit verify
```

- `lineage verify` checks the lineage spine or legacy lineage chain. Read the individual
  verdicts and the evidence covered by that invocation.
- `audit verify` checks the workspace audit evidence. Preserve failures and
  unavailable checks; do not infer signer trust from a successful exit alone.

Report completion only after the requested artifact and acceptance checks
also pass. Intact lineage evidence alone does not prove that the deliverable is correct
or that every relevant action was recorded.

## Verifying this skill's own install

Installs of this skill are receipt-backed. To confirm `bernstein` is on PATH
and the bundled skill asset resolves in this session:

```bash
bernstein skills package show
```

To prove the skill content the session is driving matches what was
installed:

```bash
bernstein skills package verify --dest <path-to-this-skill-directory>
```

Exit 0 means the installed tree's content address matches a receipt
anchored in the lineage spine and audit chain. These two commands are the
self-check contract the multi-host conformance sweep replays per agent host
(`bernstein skills package conformance`).

## Notes

- Never mark a goal done from agent output, a session ID or receipt integrity
  alone; check the accepted result and the scope of its evidence.
- If the required interface is unavailable, identify it and follow the
  relevant host setup. Do not reimplement orchestration inline.
- See `references/worked-examples.md` for bounded examples and
  per-host invocation notes.
