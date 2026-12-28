# Worked examples

The skill uses the tools actually exposed by its host. The local MCP bridge
and the separate hosted read-only verifier are different interfaces. A host
that already permits CLI execution can also use the local commands below.

## Read an existing result

These are intended steps, not transcripts of a verified host installation:

1. Discover the session's tools and record the client and server versions.
2. For the local bridge, call `bernstein_status` with `detail: false`.
   For an existing run, call `bernstein_run_status` with its exact `run_id`.
3. For the hosted verifier, call `server_info`, then `verify_receipt` with
   the public example or a receipt approved for that service.
4. Report each observed response. An unavailable coordinator, absent tool
   or unknown signer stays explicit. Do not start a job to manufacture
   evidence for this read-only check.

## Report and operations examples

| Request | Bounded deliverable | Evidence to inspect |
| --- | --- | --- |
| Summarize an approved synthetic incident snapshot | A report citing the supplied observations and marking unknowns | Exact input digest, output artifact, acceptance checks and run receipt |
| Check a supplied service inventory | A list of version mismatches and unknown states from the snapshot | Source references, reproducible comparisons and reviewer result |
| Review an existing run | A status and receipt interpretation | Actual tool responses, run ID and the limits of signature/chain verification |

The first two require the existing approval for that exact workflow.
They do not inspect or change production services. A template, submitted
run or output file alone is not evidence that the work passed acceptance.

## Approved CLI example

```bash
# 1. Submit
bernstein run -g "add retry with backoff to the payment client and cover it with tests"

# 2. Monitor until tasks settle
bernstein status
bernstein cost

# 3. Verify the finished run (run id is printed by `bernstein run` / `status`)
bernstein lineage verify run-2026-07-11-a1b2
bernstein audit verify
```

This is an example, not a captured client run. Completion also requires
the requested artifact and its acceptance checks. A non-zero verification
exit means that invocation did not establish a valid result; retain the
actual error and the unavailable checks. Do not infer tampering from an
exit code alone.

## Host notes

### Claude Code

- Install the plugin (bundles this skill, slash commands, and MCP server
  registration), or copy this skill directory into `.claude/skills/`.
- With the plugin: `/bernstein:run <goal>`, `/bernstein:status`,
  `/bernstein:stop`.
- With MCP registered: `bernstein_run`, `bernstein_status`,
  `bernstein_cost`, `bernstein_stop`, `bernstein_approve` tools.

### Codex CLI

- Copy this skill directory into `.codex/skills/` (project) or
  `~/.codex/skills/` (user), or drive the CLI directly from shell.

### Gemini CLI

- Copy this skill directory into `.gemini/skills/` or invoke the CLI
  directly; `bernstein mcp` also serves the tools over MCP stdio.

### Copilot CLI

- Copy this skill directory into `.github/skills/` (project) or
  `~/.copilot/skills/` (user).

### Cursor

- Copy this skill directory into `.cursor/skills/`, or install the Cursor
  plugin under `packages/cursor-plugin/`.

If a host scans a different directory, install with an explicit
destination:

```bash
bernstein skills package install --dest <host-skills-dir>/bernstein-run
```

## Receipt-backed install

Every install path above can be anchored to the workspace audit chain:

```bash
# Copy the bundled skill into a host directory and anchor a receipt
bernstein skills package install --host claude --scope project

# Anchor a tree the host already installed (e.g. a plugin checkout)
bernstein skills package install --dest <installed-dir> --record-only

# Later: prove the tree still matches what was anchored
bernstein skills package verify --dest <installed-dir>
```
