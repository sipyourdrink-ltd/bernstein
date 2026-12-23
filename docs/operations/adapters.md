# Adapter conformance + capability report

## Building an adapter from the template

The cookiecutter template in `templates/adapter_plugin` produces an adapter
that can be constructed without arguments; `cli_path=` optionally selects
the executable. Pass `prompt`, `workdir`, `model_config`, and `session_id` as
keywords to `spawn`. It launches with `Popen` and returns
`SpawnResult(pid, log_path, proc)` immediately. Read output from the log and
inspect the process handle for completion; launch and log-file errors raise.
Positive `timeout_seconds` values arm the base timeout watchdog.

Adapt the sample `run --description`, `--model`, and `--effort` flags to your
CLI. The template appends `system_addendum` to the prompt and refuses
unsupported multimodal attachments. MCP and scope-based budget flags need
CLI-specific implementation. Its generated tests use mocked processes; the
repository regression test also launches a local fake CLI with no network.

## Selecting a Codex model

Use `bernstein run --cli codex --model <model>` with an ID available to your
account. In the interactive Codex CLI, use `/model` to check the choices.
[Availability varies by sign-in method and workspace](https://learn.chatgpt.com/docs/models).

For a Codex step in a Codex run, a concrete task model takes precedence
over the role model. If neither is set, a run model replaces a Claude tier
such as `sonnet` from a role template or a retry. This also applies on crash
resume. Bernstein records the requested ID in the session and model-call
ledger and passes it to `codex exec -m`. The provider decides which models
and efforts it accepts.

## Post-exit adapter results

Before finalizing a model call, Bernstein checks the result of the same
adapter invocation, including after resume. A reported abort overrides a
zero exit code or a success marker. An earlier session abort keeps its
original reason.

Bernstein waits up to one second for a callback that can report an
abort. A mandatory callback sets `post_exit_outcome_checked=False` before
it starts and publishes `True` only after checking the outcome and recording
any refusal. A callback that times out or exits without confirmation fails
the call with `adapter post-exit callback incomplete` unless a more specific
failure is known. Codex requires a completed turn in the JSON event stream
for a clean check. A local effort header alone is insufficient. An adapter may set
`post_exit_bookkeeping_only=True` only for work that cannot change the
outcome. Letta's memory export and metadata writes can finish separately.

If an in-process invocation is still running or its result is missing
when cleanup finishes waiting, the call fails with
`in-process adapter outcome unavailable`. In both cases a known provider
error takes precedence over the generic error. Inspect the session log
before deciding whether to retry.

## Claude terminal results and the model-call ledger

Claude can emit a terminal `result` whose `subtype` is `success` even when an
API call failed or the turn was interrupted. The wrapper preserves `is_error`,
`api_error_status` and `terminal_reason` in the completion marker. The ledger
records a failed call for an explicit error flag, a numeric HTTP error status
(400–599), or `aborted_streaming` / `aborted_tools`. Error labels are fixed
application strings with the numeric status when present; provider error text
is not used as a label.

The reader keeps the original subtype and retains existing abort and process
exit precedence. A SIGTERM sent only to clean up a completed process does not
turn a valid success into a failure. Older markers without these optional
fields keep their previous interpretation. An explicit error subtype,
interrupted turn or valid HTTP error survives malformed optional fields.
Otherwise invalid status types leave the marker inconclusive even on exit
zero. A ledger write failure also leaves it available for retry. Model-call
results remain separate from task acceptance and quality gates.

## Checking adapter conformance

`bernstein adapters check` answers one question:

> Of the adapters this install declares, which ones are reachable on
> this machine, which ones conform to the contract, and which ones are
> missing binaries or have drifted?

The report is a one-shot check. Re-running it is cheap (no
network, no agent spawn) and the output is consumable both by humans
(Rich table) and by CI dashboards (`--format json`).

The adapter registry inventory and conformance reports answer different
questions. For the integrations catalog and adapter use cases, see the
[integrations index](../adapters/index.md).

## TL;DR

| Command | When to use it |
|---------|----------------|
| `bernstein integrations list` | Browse the integration catalog and its adapter use cases |
| `bernstein adapters list` | Inventory registered adapters, source paths, and binary availability; use `--json` for JSON |
| `bernstein adapters list-status` | Compact conformance report without version capture; use `--format json` for JSON |
| `bernstein adapters check` | Full conformance report, including binary path and captured version; use `--format json` for JSON |
| `bernstein adapters check <name>` | Full report for one named adapter, including version information |
| `bernstein adapters check --strict` | Strict full report: only `ok` and `skip` rows exit 0, any `fail` row exits 1; an unknown named adapter exits 2 |
| `bernstein adapters verify <name>` | Re-derive the admission fingerprint and check it against the sealed receipt |
| `bernstein adapters verify <name> --seal` | Seal and anchor a fresh admission receipt from the current evidence |

## What every row contains

```
AdapterStatus(
    name="claude",
    module_path="bernstein/adapters/claude.py",
    binary_resolved="/usr/local/bin/claude",
    version_string="1.0.42",
    capabilities=frozenset({"--model", "--effort", "--permission-mode", ...}),
    conformance="ok",
    conformance_detail="",
    last_modified_utc="2026-05-17T16:15:21.849480+00:00",
    contract_hash="8a3f42703dc55c2442ca8c0620bd25fd1823748e970d03519434ac885439dbc5",
)
```

Field-by-field:

* **name** - registry key.
* **module_path** - repo-relative source path of the adapter module.
* **binary_resolved** - `shutil.which(binary)` output, or `None` when
  the binary is not on `PATH` (or the adapter is a no-binary wrapper
  such as `mock`, `generic`, or `openai_agents`).
* **version_string** - first non-empty trimmed line of
  `<binary> --version`, captured with a 5-second timeout. `None` when
  the call fails, times out, or the binary is missing.
* **capabilities** - flags + subcommands the contract YAML declares
  as the required surface. Empty when no contract exists.
* **conformance** - one of `ok` / `fail` / `skip`. See verdict table
  below.
* **conformance_detail** - human-readable reason. Empty on `ok`.
* **last_modified_utc** - ISO-8601 UTC mtime of the adapter module
  file. Useful as a cache key in dashboards.
* **contract_hash** - SHA-256 of the loaded contract bytes. Empty
  when the adapter has no contract on disk.

## Verdict table

| Verdict | When? |
|---------|-------|
| `ok`    | Binary present, `<binary> --help` advertises every required flag and subcommand |
| `fail`  | Binary present but help text is missing at least one required token (contract drift) |
| `skip`  | No contract on disk, or binary missing, or `--help` failed / timed out |

`skip` is the default state for adapters that simply have no contract
yet - operators see "we know about it, but we haven't promised what
it does". `fail` is the only verdict that should ever turn red on a
healthy install. To distinguish a skipped check from successful
conformance, inspect `conformance_detail`: it gives the reason for a
`skip` and is empty for `ok`.

## JSON contract

```json
{
  "adapters": [
    {
      "name": "claude",
      "module_path": "bernstein/adapters/claude.py",
      "binary_resolved": "/usr/local/bin/claude",
      "version_string": "1.0.42",
      "capabilities": ["--effort", "--include-hook-events", "--model"],
      "conformance": "ok",
      "conformance_detail": "",
      "last_modified_utc": "2026-05-17T16:15:21.849480+00:00",
      "contract_hash": "8a3f4270..."
    }
  ],
  "summary": {
    "total": 46,
    "reachable": 10,
    "conform": 6,
    "fail": 0,
    "skip": 38
  }
}
```

Capabilities are emitted as a sorted list so downstream diffs are
stable.

## Strict mode

`--strict` flips the process exit code:

* No `fail` rows -> exit `0`.
* Any `fail` row -> exit `1`.

`skip` rows are tolerated - they typically reflect "operator has not
installed this CLI yet", which is informational not actionable.

## Conformance check details

The check is in-process and never spawns pytest:

1. `shutil.which(binary)` resolves the upstream CLI.
2. If reachable, `<binary> --version` is captured with a 5s timeout.
3. The contract YAML (when present) is loaded and hashed.
4. The contract's required flags + subcommands are matched against
   `<binary> --help` output (token-boundary regex; ANSI escapes are
   stripped).

Adapters that lack a contract YAML fall through with `conformance ==
"skip"` and an empty capability set. The report is a survey surface, so a
`skip` here is informational.

At the spawn boundary the same `skip` is not informational. Admission
receipts refuse an adapter whose conformance verdict is anything other than
`ok` and seal a refusal record naming the reason and the remediation, so an
unverified adapter cannot receive task context on the strength of being
importable. See [adapter admission receipts](../adapters/admission-receipts.md).

## CI integration

```yaml
# .github/workflows/adapters-check.yml
- name: Adapter conformance gate
  run: bernstein adapters check --strict --format json | tee adapters.json
```

Dashboards parse `adapters.json` and surface per-adapter trend lines.
The `contract_hash` field is the recommended cache key when stitching
historical reports.

## Related commands

* `bernstein adapters list` - quick "what ships?" enumeration; no
  contract probing.
* `bernstein adapters contract-check <name>` - deeper contract check
  for a single adapter (includes model-list assertions when an auth
  secret is set).
* `bernstein adapters verify <name>` - re-derive the deterministic
  admission fingerprint and check it against the sealed receipt; exits
  non-zero when the adapter would be refused at spawn.
* `bernstein doctor` - host-readiness checks; surfaces a subset of the
  adapter status alongside other environment signals.
