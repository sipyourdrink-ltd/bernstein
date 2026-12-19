# Replay

`bernstein replay` re-displays the events from a past orchestration run so you can debug, diff, and reproduce. It has a single command surface with several subcommands:

- **`bernstein replay <RUN_ID>`** - the original replay, optionally with task-trace re-submission.
- **`bernstein replay diff RUN_A RUN_B`** - localise the first divergence between two recorded runs.
- **`bernstein replay export <AGENT_ID> [OUT]`** - write a portable per-step receipt.
- **`bernstein replay publish <AGENT_ID> [OUT]`** - write a redacted receipt for publishing (needs `--yes-i-want-to-publish`).
- **`bernstein replay verify <RECEIPT>`** - offline verifier for an exported or published receipt.
- **`bernstein replay diff-journal A B`** - per-step divergence finder across two journals.

## Choosing replay inputs

These replay modes read different recorded data; choose the identifier or file that matches the job:

| Job | Command and identifier/file | Recorded data read |
|---|---|---|
| Display run events | `bernstein replay <RUN_ID>` (or `latest`) | The run's event journal under `.sdd/runs/<RUN_ID>/` (the `journal.jsonl` run journal). |
| Compare run events | `bernstein replay diff <RUN_A> <RUN_B>` | The two runs' recorded event logs (`events.jsonl`) under `.sdd/runs/`. |
| Display an agent's steps | `bernstein replay <AGENT_ID>` | That agent's per-step journal under `.sdd/runtime/journal/<AGENT_ID>/`. If this journal directory exists, a plain identifier resolves here first, ahead of run-event or task-trace replay. |
| Compare agent journals | `bernstein replay diff-journal <AGENT_A> <AGENT_B>` | The two agents' per-step journals under `.sdd/runtime/journal/`. |
| Verify a receipt offline | `bernstein replay verify <RECEIPT>` | The supplied exported or published receipt file; it does not read the run journal. |
| Re-submit a task trace | `bernstein replay <TASK_ID>` (when no agent journal or run with that ID takes precedence) | The latest recorded trace for that task under `.sdd/traces/`; submits a new task from its snapshot. |

The run-journal check is a flag on run replay: `bernstein replay <RUN_ID> --verify` checks that run's journal chain. It is distinct from the `verify` verb, which verifies a receipt file offline.

## What replay does (and doesn't do)

Replay is **deterministic re-display** of a past run's recorded events. Every event the orchestrator emitted - `run_started`, `agent_spawned`, `task_claimed`, `task_completed`, `task_verification_failed`, `agent_reaped`, `run_completed` - is replayed in order with its original timing offsets.

What replay **does not** do:

- It does not re-execute external HTTP calls. Any HTTP traffic the original agents performed (LLM API calls, GitHub API writes, webhook deliveries) is captured in the log but not re-issued.
- State mutations to remote services (a PR opened, a Slack message sent, a row inserted into your database) are **not** rolled back or repeated.
- It does not re-create branches or worktrees. The git state is whatever your repo currently is.

For full re-execution of the **same task** with a (potentially different) model, use the task-trace mode: `bernstein replay <task_id> --model opus`. This re-submits the original task description (plus any `--extra-context` you provide) as a new task on the running server and waits for it to finish, then renders a diff between the original and the new `result_summary`. (`cli/commands/advanced_cmd.py`.)

## Where replay state lives

```
.sdd/
  runs/
    <run_id>/
      journal.jsonl          # canonical Merkle-chained event journal (one JSON event per line)
      metadata.json          # session metadata (started_at, git_branch, git_sha, config_hash)
      divergence_report.json # written by `replay --verify` when a step diverges
  traces/
    <task_id>-<timestamp>.json  # per-task traces (used by task-trace replay)
```

- The canonical run-event journal is `journal.jsonl`, written by the always-on `EventJournal` (`core/replay/journal.py`). Each event chains as `H(prev_hash, event_type, payload_hash, monotonic_index)` and the head hash identifies that surviving journal state. A complete finished-journal identity requires an independent head/count seal.
- Recording is on by default; `BERNSTEIN_REPLAY_RETENTION=N` bounds how many past run journals survive on disk (oldest run directories are pruned) instead of an on/off gate.
- Capsule-governed finalization can seal the journal head and count outside the journal, so finished-journal identity and artifact provenance share an independently committed root where that seal exists.
- Session metadata is parsed by `read_session_replay_metadata()` from `core/runtime_state.py`.
- Task traces are loaded by `TraceStore` (`core/observability/traces.py`).

## Verifying and rebuilding from the journal

- `bernstein replay <RUN_ID> --verify` recomputes the journal's Merkle chain, reports reader coverage and the journal-identity verdict, or names the exact first divergent step index. An unsealed intact journal reports `identity=unverifiable`, not byte-identity. On divergence it writes `divergence_report.json` (`step_index`, `expected_hash`, `actual_hash`) and exits non-zero. An injected non-deterministic tool result surfaces as a precise hash mismatch rather than a silent drift.
- `bernstein replay <RUN_ID> --from-step N` rebuilds a deterministic state projection by walking events `[0, N)`. Two independent invocations produce byte-identical output, so the reconstruction is reproducible.

The fingerprint shown after a replay is the Merkle head over the journal's event chain; identical decision streams produce identical heads, which proves the compared journal states are the same. It does not prove either journal is complete unless that head also matches an independent seal.

---

## `bernstein replay`

**Synopsis:** `bernstein replay RUN_ID_OR_TASK_ID [flags]`

**Flags:** *(source: `cli/commands/advanced_cmd.py`)*

| Flag | Default | Meaning |
|---|---|---|
| `RUN_ID_OR_TASK_ID` | required | Run ID, the literal `latest`, the literal `list`, or a task ID. |
| `--sdd-dir PATH` | `.sdd` | Path to the `.sdd` state directory. |
| `--as-json` | off | For recorded-run replay, emit one JSON object with `run_id`, an `events` array, and optional `metadata`, instead of the Rich table. |
| `--limit N` | none | Show only the first N events. |
| `--model NAME` | none | Override model for **task-trace replay** (e.g. `opus`, `sonnet`, `o3`). |
| `--extra-context TEXT` | none | Append extra hint text to the replayed task description. |

**Resolution rules:**

- `bernstein replay list` - print every recorded run with timing, branch, SHA, event count, log size.
- `bernstein replay latest` - select the highest orchestration run ID in directory-name order. The default timestamp IDs sort chronologically. If only `task-*` journals exist, replay the highest task ID in the same order.
- `bernstein replay <run_id>` - replay a specific run by directory name.
- `bernstein replay <task_id>` (no run with that ID exists) - falls through to **task-trace replay**: re-submit the task and diff result summaries.

The Rich table columns are `TIME` (offset from `run_started`), `EVENT`, `AGENT`, `TASK`, `DETAIL`. Common detail keys: `model`, `role`, `cost_usd`, `fingerprint`, `tick`, `failed_signals`. Events are colour-coded by type (`run_started` / `task_completed` are green; `agent_reaped` and `task_verification_failed` are red).

```bash
# What ran most recently?
bernstein replay latest

# Specific run, machine-readable
bernstein replay 20260415-143022 --as-json | jq '.events[] | select(.event=="task_completed")'

# Re-execute task T-abc123 on Opus instead of whatever it ran on originally
bernstein replay T-abc123 --model opus --extra-context "Make sure tests pass on Python 3.11."
```

---

## Machine-readable output (`--as-json`)

The flag is `--as-json`, and every subcommand emits a payload on success:

| Surface | Emits on success |
|---|---|
| `bernstein replay <RUN_ID> --as-json` | `{run_id, events[], metadata?}` for a recorded run. An empty journal returns `events: []`. The `--limit` option bounds the events array. |
| `bernstein replay <AGENT_ID>` | `{agent_id, head_hash, steps, entries[]}` |
| `bernstein replay <RUN_ID> --verify` | resolved `run_id`, chain verdict, coverage, identity, event count and unauthenticated fields on an intact journal |
| `bernstein replay diff-journal A B` | `{diverged, seq, fields_changed[], left_values, right_values, reason}` |
| `bernstein replay debug ...` | head hash, step count, receipt path, whether it was signed |
| `bernstein replay export` | `{agent_id, output, head_hash, steps, signed}` |
| `bernstein replay publish` | the same, **plus `original_head_hash`** |
| `bernstein replay verify <RECEIPT>` | `{ok, head_hash, steps, errors, signed}` |

Recorded-run output is a single JSON envelope, not one JSON object per event.
Use `.events[]` to select its events, as in the examples above. `metadata`
is included only when recorded session metadata is available. This envelope
is distinct from the per-agent journal view (`entries[]`) and the
run-journal verification or receipt-verification results shown in the table.

`publish` reporting both hashes is the machine-readable form of what redaction
means: it rewrites the payloads, so the published head is *not* the exported
one. A script comparing `head_hash` across an export and a publish of the same
agent would otherwise reasonably conclude something had been corrupted.

**Receipt verification failures are JSON with `--as-json`.** A malformed
receipt exits `1` and emits an error envelope on stdout:

```json
{
  "ok": false,
  "error": "receipt_malformed",
  "detail": "<diagnostic text>"
}
```

`detail` contains diagnostic text; `error` is the machine-readable discriminator.
A well-formed receipt that fails verification also exits `1`, but emits the
normal result `{ok: false, head_hash, steps, errors: [...], signed}` instead.
It has an `errors` array and **no `error` key**. Both outcomes are parseable JSON:
branch on the `error` discriminator rather than inferring the category from a
JSON parse failure.

A missing receipt instead exits `2` and emits
`{"ok": false, "error": "receipt_not_found", "detail": "receipt not found: <path>"}`.
Successful verification exits `0` with `ok: true` in the normal result.
Without `--as-json`, verification failures remain human-readable prose.

**The exit code is the verdict, not the payload.** This was true when these
verbs ignored `--as-json` and it stays true now that they honour it: `verify`
emits a payload *and* exits non-zero on a receipt mismatch, so a caller that
reads stdout and ignores the exit status still sees a refused chain as a
success. A payload is not an assertion that the operation succeeded. Check the
exit code first and treat any payload as detail.

## Subcommands

Beyond the base run/task replay, `bernstein replay` exposes subcommands for diffing runs and for exporting and verifying portable receipts.

### `bernstein replay diff RUN_A RUN_B`

Localises the first divergence between two recorded runs. Walks both event chains in lockstep and reports the first step whose hash differs, so a non-deterministic drift between two runs surfaces as a precise step index rather than a wall of diff.

```bash
bernstein replay diff 20260415-143022 20260415-150118
```

### `bernstein replay diff-journal A B`

Per-step divergence finder across two journals. Like `diff` but operates directly on two journal paths, reporting the first step index where the chains diverge.

`--as-json` emits `{diverged, seq, fields_changed[], left_values, right_values, reason}`, and the command exits `1` when `diverged` is true, so the exit code and the payload agree.

### `bernstein replay export <AGENT_ID> [OUT]`

Writes a portable per-step receipt for an agent's journal. The receipt carries the step chain and its head hash so it can be verified offline by another party.

The destination is an optional **positional** argument, not a flag. Omit it and
the receipt lands at `.sdd/runtime/receipts/<AGENT_ID>.tar`.

```bash
# explicit destination
bernstein replay export backend-abc receipt.tar

# default destination: .sdd/runtime/receipts/backend-abc.tar
bernstein replay export backend-abc
```

### `bernstein replay publish <AGENT_ID> [OUT]`

Same as `export`, but produces a redacted receipt suitable for publishing. Sensitive fields are stripped while the head hash still anchors the visible steps. The destination is positional, as for `export`.

**`--yes-i-want-to-publish` is required.** Local-only is the default, and
`publish` is the only path that writes outside `.sdd/runtime/`. Without the flag
it refuses and exits 2. The flag is scoped to this verb: passing it to `export`,
`verify` or any other spelling is **refused by name**, not silently dropped.

```bash
# explicit destination
bernstein replay publish backend-abc receipt.public.tar --yes-i-want-to-publish

# default destination: .sdd/runtime/receipts/backend-abc.tar
bernstein replay publish backend-abc --yes-i-want-to-publish
```

A published receipt is **not** a drop-in substitute for an exported one, in two
ways worth knowing before you build a pipeline on it:

- **Pin verification to the published `head_hash`.** Use
  `bernstein replay -- verify <published> --head <published_head_hash>`.
  The `--` passes `--head` to the replay verifier. Use `original_head_hash`
  to correlate the published receipt with the original.
- **It drops `blob_refs` and ships `blob_digests: []`**, where an exported
  receipt keeps them. Redaction rewrites the payloads the chain is computed
  over; that is what makes the head differ, and it is why the visible steps
  still anchor while the blobs no longer resolve.

### `bernstein replay verify <RECEIPT>`

Offline verifier for an exported or published receipt. Recomputes the receipt's chain and reports byte-identity or the first divergent step. Exits non-zero on mismatch.

```bash
bernstein replay verify receipt.json
```

### `bernstein replay repair <RUN_ID>`

Truncate a crash-torn journal tail so a suspended task can resume. A crash partway through an append can leave the journal with a truncated final line (no trailing newline); the tolerant reader discards that line and `resume` refuses the journal. The repair removes exactly that trailing fragment -- the surviving head is unchanged byte for byte -- and reports a no-op on a clean journal. It refuses (without writing) a discard in the middle of the file (corruption, not a torn write) and a truncation that would contradict an external seal.

```bash
bernstein replay repair run-20260816-1015
```

---

## Common use cases

**Reproduce a flaky failure.** Run `bernstein replay latest` and read the `EVENT` column for `task_verification_failed` rows to see exactly which gate failed and on which agent. The detail column carries the failed signal names; cross-reference with `.sdd/traces/` for the agent's full transcript. For a machine-readable pass, use `bernstein replay latest --as-json | jq '.events[] | select(.event=="task_verification_failed")'`.

**Compare models on the same task.** Find the run where the task succeeded:

```bash
bernstein replay latest --as-json | jq '.events[] | select(.event=="task_completed")'
```

then re-run with a different model:

```bash
bernstein replay T-abc123 --model sonnet --extra-context "Use Pydantic v2"
```

The CLI prints a diff of the two `result_summary` strings.

**Verify a fix.** After fixing a bug, run the failing task again with `bernstein replay <task_id>` and compare. If the fingerprint changes only in the expected places, you have evidence the fix held.

---

## Limits

- Replay does not re-issue HTTP calls. Mocking a remote dependency from the original log is not supported - agents in task-trace replay make **fresh** calls.
- Side effects to remote services (PRs, messages, webhooks, DB rows) from the original run are **not undone** by replay. There is no "rewind" mode.
- Run-event replay only re-renders what was recorded. If the `EventJournal` (`core/replay/journal.py`) did not capture an event class, it will not appear.
- Fingerprints depend on the exact recorder version. A replay log written by an older Bernstein may produce a different fingerprint when re-fingerprinted by a newer build.
- Task-trace replay submits a **new** task - it does not retroactively re-run the original task in place. The original task's record stays in the archive untouched.

For deeper integrity guarantees, see [`fingerprint`](../cli-reference.md#bernstein-fingerprint) (re-computes the run's SHA-256 and verifies it against a stored reference).
