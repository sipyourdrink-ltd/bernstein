# `bernstein run` operator notes

This document covers the `bernstein run` surface and operator-facing
flags. Other run-related docs:

* [`run_names.md`](run_names.md) -- the memorable deterministic run-name
  generator.
* [`runbooks.md`](runbooks.md) -- recovery playbooks for stuck or
  failed runs.
* [`run-manifest.md`](run-manifest.md) -- inspect the saved declaration for a run;
  [`team-manifests.md`](team-manifests.md) -- inspect reusable team definitions.
* [`run-bom.md`](run-bom.md) -- inspect the bill of materials projected from a
  run's recorded lineage.

## Quiet agent logs

The log-growth check requests shutdown after 180 seconds of observed
inactivity by default. Its first nonempty log sample establishes a baseline.
A change in line count or detected Git activity restarts the interval. An
empty log alone cannot trigger this check. The check runs periodically, so
it can report a longer interval when the next observation comes late.

Git activity is a new commit or a file change since the previous sample in
the agent's own worktree, leaving out ignored files and `.sdd/`. Uncommitted
files that stay as they are do not count. An agent without a worktree is
judged by the main checkout, where changes made by others count as well.

The first shutdown request starts the grace period. Additional quiet
samples leave that timestamp alone. Heartbeat, completion and other
recycling checks still run independently.

When the agent becomes active again, the request is withdrawn: its signal
file is removed and the agent counts as running. The file stays if it had
replaced a signal sent for another reason. A later reason to stop the agent
starts a new grace period. An agent that has already read the signal may
still exit.

## Selected policy during server recovery

Use `--seed` to choose a file explicitly. The next choices are
`BERNSTEIN_SEED_PATH`, the project's `.bernstein/` directory and the project
root. In each directory `bernstein.yaml` takes precedence over `bernstein.yml`.
The [plan loading guide](../architecture/plans.md#plan-loading-and-execution)
covers plan steps and run overrides.

Inline goals and saved plans retain the entire policy. A seed requires a
nonempty string `goal` unless `--from-plan` supplies the work. That flag
permits an absent key. It still rejects an empty or invalid value. An
unreadable or invalid seed stops startup before cleanup. The diagnostic
names the path and the failing setting or read error without its value.

The server, spawner and watchdog inherit the selected absolute path and
explicit run overrides. Each launch validates that file again, including
after a restart. Separate supervisors keep independent selections and
validation leaves parent tuning alone. Operators can inspect `seed_path`
in `.sdd/runtime/supervisor_state.json`, which omits the goal and file
contents. Older snapshots remain readable.

## Internal selected-task attachment preview

No CLI or REST attachment execution is exposed yet. Internal callers must
explicitly `await store.initialize_store_identity()` before using
`await store.preview_attachment(manifest_json, existing_pools)`. Initialization
creates `<jsonl_path>.identity.json` once, with exactly
`{"schema_version":"task-store-identity/v1","store_id":"<uuid4 hex>"}`.
Legacy stores need this step too; restart/restore must preserve the file.
Back up the identity alongside the task JSONL and any attachment state.

The closed `task-attach/v1` JSON manifest requires `run_id` (`attach-` plus
32 lowercase hex characters), `store_id` (32 lowercase hex characters),
`tenant_id`, nonempty `tasks` (`task_id`, integer `version >= 1`), `limits`
(`max_accepted_claims`, `max_concurrency`, `max_elapsed_seconds`, all integers
at least 1, and `resources`: existing `pool`, integer `max_slots >= 0`), and
`derived_work` (`max_retries_per_task`, integer at least 0). Unknown/missing
keys, duplicate keys/task IDs, coercions and nonfinite numbers are rejected.
The pool must be valid and `ENFORCE`; slots add a ceiling without taking grants.

Preview validates identity, tenant and exact task versions under the store
lock and returns detached `tasks` sorted by ID plus `manifest_sha256`: SHA-256
of the complete compact, sorted-key UTF-8 JSON with Unicode unescaped.
Dependencies never expand the selection. Preview creates no files or identity,
changes no task/history/audit state, takes no leases/grants and launches nothing.
Attachment IDs never populate administrative `TaskCreate.run_id`. Future
execution permits only bounded retries, with descendants charged to the original
task's retry allowance; decomposition and follow-ups are forbidden.

## Image attachments (`--attach`)

`bernstein run` accepts one or more `--attach <path>` arguments to
hand operator-supplied images (screenshots, diagrams) to the spawned
agent. Repeat the flag for multiple files:

```
bernstein run --goal "Reproduce the failure shown" \
  --attach ./screenshot.png \
  --attach ./architecture.svg \
  --cli claude
```

### Capable adapters

Only `claude` and `gemini` accept attachments. Selecting any other
adapter (`codex`, `aider`, `qwen`, ...) with `--attach` aborts the
run BEFORE any process is launched with a `UsageError` that names
the capable adapters.

Verify which adapters are installed and what each one advertises
before pinning `--cli`:

```
bernstein adapters list             # every adapter Bernstein can detect
bernstein adapters check claude     # confirm a specific adapter resolves on PATH
bernstein doctor                    # broader environment smoke test
```

The capability gate uses
`bernstein.core.agents.multimodal.is_multimodal_capable`; the
inventory it consults is authoritative.

### Wire format

Attached files are read at spawn time and inlined into the prompt
body as base64-encoded `<attachment>` blocks at the head of the
prompt:

```
<attachment mime="image/png" sha256="<64 hex chars>">
<base64 payload>
</attachment>

<original prompt body>
```

Both adapters use the same wire format so a replay path can
verify exact bytes regardless of provider.

### Provenance

At spawn time, for every attachment declared for a worker, the
orchestrator:

1. Hashes the raw bytes (SHA-256) and stores them once in the
   content-addressed blob store at `.sdd/cas/`. The hash is taken over
   the bytes that actually travel to the model API, so a source file
   edited between encode and attest cannot desynchronise the record.
2. Appends a `multimodal.attach` event to the HMAC-chained audit log
   carrying `(sha256, mime, operator_install_id_sig, worker_id,
   turn_seq, worktree_id, prev_chain_digest)`. Tampering with the
   on-disk log fails verification.
3. Stamps the resolved digests on the session and its tasks. When such
   a task completes through the artifact path, its signed lineage entry
   carries them in `attachment_digests`, so the receipt names every
   input the turn consumed and not only the code it read.

CAS and the audit chain live under the run's `.sdd/`, not under a
per-session worktree: one shared chain is what lets a cross-worktree
read be refused rather than merely missed.

Replay over the exported chain reproduces the exact bytes the model
API saw on the original turn. Substituting bytes breaks the chain.

`attachment_digests` is an additive, optional field: an entry recorded
for a task with no attachments omits it entirely and keeps the exact
entry hash, HMAC and signature it had before attachments were wired.
The digests are deliberately *not* recorded in `parent_hashes` --
that list is the artefact's own ancestry, and the tip projection reads
two or more parents as a fork merge, so an attached image recorded
there would both mis-type the relation and make every attached linear
write look like a merge.

> The `multimodal-attachment://<sha256>` URI built by
> `lineage_signer.build_attachment_parent_uri` targets the `parents`
> list of the WAL-backed `persistence.lineage.LineageWriter` record,
> which is deprecated and carries no such field. It is unused by the
> shipping path; `attachment_digests` on the signed entry is what a
> verifier reads.

### Isolation modes

Attachments are carried by the direct-subprocess spawn path, where the
capable adapter inlines the encoded bytes from inside its `spawn()`
call. The container, sandbox, runtime-bridge and in-process paths
render their own command or speak a protocol with no attachment slot,
so a run that combines them with attachments is refused up front rather
than silently dropping the bytes between the audit event and the model.

### Worktree pinning

The audit-chain event embeds the worktree id of the attaching
worker. A worker in a different worktree cannot resolve the
attachment back to bytes; the resolver raises
`WorktreeAccessDenied` on cross-worktree attempts. This protects
session-shared state where multiple worktrees coexist.

The resolver reads the `multimodal.attach` events through the
chain's authenticated scan, so the worktree it grants access to is
one the HMAC linkage actually attests. If the chain does not verify
-- for example because something appended an attach row into the
audit directory without the audit key -- the lookup refuses with
`AttachmentChainUnverified` rather than trusting the row. Run
`bernstein audit verify` to see the per-entry errors behind the
refusal.

Crash resume is what reads through that resolver in normal operation.
A resumed worker rebuilds its attachments from CAS rather than
re-reading the operator's files, which may have been edited or deleted
by the crashed agent: the attested bytes are the ones the original turn
sent, so the resumed turn is byte-identical. The read is pinned like
any other, so a resume that lands in a different worktree, or against a
chain that no longer verifies, fails rather than substituting bytes.

### Task YAML

Plan-file steps accept an `attachments:` list:

```yaml
name: Reproduce failure
stages:
  - name: investigate
    steps:
      - title: Describe the screenshot
        role: backend
        attachments:
          - ./screenshot.png
          - ./architecture.svg
```

Plan-declared attachments go through the same dispatch as `--attach`:
CAS storage, the `multimodal.attach` event, the worktree pin, and the
recorded digests all apply. The difference is scope -- a `--attach`
entry applies to every worker the run spawns, a step's `attachments:`
list only to the workers spawned for that task. A path declared both
ways is stored and attested once.

Unlike `--attach`, which Click validates as an existing file, a
plan-declared path is only checked when the worker is about to spawn.
A path that does not resolve to a readable file aborts that spawn with
the offending paths named, rather than running the agent text-only.

`attachments` must be a list: a scalar value (e.g.
`attachments: ./screenshot.png`) fails the plan load with
`PlanLoadError`, and an explicit `null` loads as no attachments.
Non-string list items are currently coerced to strings at load
rather than rejected (#3552 tracks the full
accepted/rejected/defaulted table for plan fields).

## References

* `src/bernstein/core/agents/multimodal_attestation.py` -- the
  attachment primitives: CAS + chain write, capability gate, and the
  authenticated worktree-pinned resolver.
* `src/bernstein/core/agents/attachment_dispatch.py` -- the spawn-path
  seam that calls them, collects the declared paths, stamps the
  digests, and rebuilds the context on resume.
* `src/bernstein/core/security/audit_chain.py` -- the
  `multimodal.attach` event type and the `AuditChainStore` facade.
* `src/bernstein/core/lineage/entry.py` -- `attachment_digests` on the
  signed lineage entry.

## Per-run scorecard (`bernstein runs scorecard`)

> Distinct from [`tournament-runs.md`](tournament-runs.md): a scorecard
> is the deterministic, content-addressed projection of one run's
> *work ledger*. A tournament receipt records the selection across
> sibling attempts; a scorecard records what one run actually did.

`bernstein runs scorecard <run-id>` derives a content-addressed
scorecard from the run's work ledger and writes the artifact to
`.sdd/runs/<run-id>/scorecard/<sha256>.json`. The artifact name is the
SHA-256 of the canonical scorecard content, so re-running over the
same ledger overwrites the identical file -- the operation is
idempotent by construction.

The scorecard schema (`SCORECARD_KIND = "run_scorecard"`,
`SCORECARD_VERSION = 1`):

| Field              | Type    | Source                                           |
|--------------------|---------|--------------------------------------------------|
| `kind`             | string  | Always `run_scorecard` (discriminator)           |
| `version`          | int     | Schema version; the hash covers it               |
| `scorecard_version`| int     | Same as `version`, kept for clarity              |
| `run_id`           | string  | From `run.open` payload or ledger directory name |
| `branch`           | string  | From `run.closed` payload, else `run.*` entries  |
| `outcome`          | string  | `pr-opened` / `gate-failed` / `no-changes` / `infra-error` / `wedged` |
| `evidence`         | string  | One-line rationale, mirroring `bernstein runs report` |
| `started_at`       | float   | First ledger entry timestamp                     |
| `ended_at`         | float   | Last ledger entry timestamp                      |
| `elapsed_seconds`  | float   | `ended_at - started_at`                          |
| `host`             | string  | From the last `run.*` entry that carries `host`  |
| `parent_run_id`    | string  | From the last `run.*` entry that carries `parent_run_id` |
| `attempt_count`    | int     | Sum of `attempts` across replayed task state     |
| `steps`            | int     | Count of distinct task ids that touched the ledger |
| `tasks_total`      | int     | Count of distinct task ids                       |
| `tasks_started`    | int     | Count of `task.started` entries                  |
| `tasks_completed`  | int     | Count of `task.completed` entries                |
| `tasks_failed`     | int     | Count of `task.failed` entries                   |
| `cost_usd`         | float   | Summed from `.sdd/cost/ledger.jsonl` for this run, rounded to 6 dp |

The on-disk envelope is `{"content": <the fields above>, "sha256":
<hex>}`. The embedded `sha256` equals `SHA-256(canonical_json_bytes(content))`;
`canonical_json_bytes` uses sorted keys, compact separators, and ASCII
escapes, so the same ledger always produces the same bytes on every
machine.

### Modes

```
bernstein runs scorecard <run-id>                   # build and write the artifact
bernstein runs scorecard <run-id> --verify          # re-derive and compare to the on-disk artifact
bernstein runs scorecard <run-id> --json            # print the scorecard content as JSON
```

`--verify` exits `0` when the on-disk artifact matches the live
ledger, `1` otherwise; on mismatch it names the diverging field(s)
in the human-readable description (the JSON payload exposes the same
information under `description`). It exits non-zero with a
`ClickException` when the work ledger for the run is missing, or
when no scorecard artifact exists yet.

`--json` prints `{artifact, sha256, content}` (default mode) or
`{ok, artifact_sha256, recomputed_sha256, description, artifact_path}`
(`--verify --json`).
